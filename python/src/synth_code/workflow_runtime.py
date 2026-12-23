"""Versioned Temper review workflow definitions, atomic ledger, and event admission (SYN-6535)."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, fields, is_dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import Any, NoReturn

from .limits import LIMITS

__all__ = [
    "ALLOWED_EFFECT_KINDS", "DISALLOWED_EFFECT_KINDS", "LEDGER_FORMAT", "NATIVE_TRIGGER_SOURCES",
    "WORKFLOW_FORMAT", "AdmissionDecision", "AdmissionStatus", "CommittedEvent", "PredicateOp",
    "ProbeApproval", "RoleGrant", "ScalarPredicate", "StoppingConditions", "TriggerSpec",
    "TriggerState", "WorkflowDefinition", "WorkflowEffect", "WorkflowError", "WorkflowInputSpec",
    "WorkflowLedger", "WorkflowRefusalCode", "WorkflowRunRecord", "WorkflowRuntime", "WorkflowStep",
    "WorkspacePolicy", "canonical_digest", "describe_save_as_workflow", "normalize_event_kind",
    "resolve_workspace_policy",
]

WORKFLOW_FORMAT = "synth.temper-workflow.v2"
LEDGER_FORMAT = "synth.temper-workflow-ledger.v1"
_IDENT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_FIELD_RE = re.compile(r"^[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_LEGACY_EVENT_ALIASES: Mapping[str, str] = {
    "user.message": "input.received", "core.node.complete": "node.closed",
    "pressure.correction.recorded": "pressure.correction", "pressure.correction.revised": "pressure.correction",
    "tanha.constraint.recorded": "tanha.constraint", "tanha.constraint.revised": "tanha.constraint",
    "experiment.observation.recorded": "experiment.observation", "experiment.observation.revised": "experiment.observation",
    "index.observation.recorded": "index.observation",
}
NATIVE_TRIGGER_SOURCES = frozenset({"input.received", "pressure.correction", "tanha.constraint", "experiment.observation", "experiment.paired_grade", "hillclimb.candidate.evaluated", "swarms.result", "index.observation", "node.closed"})
# One catalogue action of ``rex_teach``. A person starts it; no event does.
REX_ACTION = "rex_action"
ALLOWED_EFFECT_KINDS = frozenset({REX_ACTION, "review_mount", "promotion_verdict", "glyph_open_seeds", "advisor_note", "confirmation_proposal"})
DISALLOWED_EFFECT_KINDS = frozenset({"wake", "message", "panel", "shell", "exec", "file_write", "network", "job_launch", "swarm_dispatch", "git_push"})
_MAX_STEPS, _MAX_RUNS_CAP, _MAX_EFFECTS_CAP, _MAX_NAME_CHARS = LIMITS.approval_preview_lines, LIMITS.artifact_comparison_events_max, LIMITS.approval_preview_lines, LIMITS.hillclimb_glyph_candidate_id_chars_max


class WorkflowRefusalCode(StrEnum):
    INVALID_DEFINITION, INVALID_REVISION = "workflow_invalid_definition", "workflow_invalid_revision"
    REVISION_NOT_FOUND, REVISION_CONFLICT = "workflow_revision_not_found", "workflow_revision_conflict"
    UNAPPROVED_PROBE, DISALLOWED_MACHINE_ACTION = "workflow_unapproved_probe", "workflow_disallowed_machine_action"
    FOREIGN_WORKSPACE_GRANT, INSUFFICIENT_ROLE_GRANT = "workflow_foreign_workspace_grant", "workflow_insufficient_role_grant"
    RUN_LIMIT_EXCEEDED, EFFECT_LIMIT_EXCEEDED = "workflow_run_limit_exceeded", "workflow_effect_limit_exceeded"
    LEDGER_CORRUPTED, INELIGIBLE_EVENT = "workflow_ledger_corrupted", "workflow_ineligible_event"
    STALE_REVISION, DUPLICATE_CONFLICT, RUN_NOT_FOUND = "workflow_stale_revision", "workflow_duplicate_conflict", "workflow_run_not_found"


class TriggerState(StrEnum):
    ACTIVE, PAUSED = "active", "paused"


class PredicateOp(StrEnum):
    EQ, NE, GT, GTE, LT, LTE = "eq", "ne", "gt", "gte", "lt", "lte"


class AdmissionStatus(StrEnum):
    FIRED, PREDICATE_MISSED, COOLDOWN, PAUSED = "fired", "predicate_missed", "cooldown", "paused"
    UNREAD, UNCONFIRMED_DELIVERY, RETRACTED_INPUT = "unread", "unconfirmed_delivery", "retracted_input"


class WorkflowError(ValueError):
    """Typed failure raised on fail-closed workflow validation or admission refusals."""

    def __init__(self, code: WorkflowRefusalCode, detail: str, *, context: Mapping[str, Any] | None = None) -> None:
        super().__init__(f"{code.value}: {detail}")
        self.code, self.detail = code, detail
        self.context = dict(context) if context is not None else {}

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code.value, "detail": self.detail, "context": self.context}


def _fail(code: WorkflowRefusalCode, detail: str, **context: Any) -> NoReturn:
    raise WorkflowError(code, detail, context=context or None)


def _to_plain(value: Any) -> Any:
    if isinstance(value, StrEnum):
        return value.value
    if is_dataclass(value) and not isinstance(value, type):
        custom = getattr(value, "_plain_override", None)
        if custom is not None:
            return custom()
        return {f.name: _to_plain(getattr(value, f.name)) for f in fields(value)}
    if isinstance(value, Mapping):
        return {k: _to_plain(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [_to_plain(v) for v in value]
    return value


class _JsonModel:
    __slots__ = ()

    def to_dict(self) -> dict[str, Any]:
        return _to_plain(self)

    @classmethod
    def from_payload(cls, raw: Mapping[str, Any]):
        if not isinstance(raw, Mapping):
            _fail(WorkflowRefusalCode.INVALID_DEFINITION, f"{cls.__name__} must be an object.")
        flds = fields(cls)  # type: ignore[arg-type]
        _deny_unknown(raw, [f.name for f in flds], cls.__name__)
        kwargs: dict[str, Any] = {}
        for f in flds:
            if f.name in raw:
                val = raw[f.name]
                if "tuple[" in str(f.type) and isinstance(val, list):
                    val = tuple(val)
                kwargs[f.name] = val
        try:
            return cls(**kwargs)
        except TypeError as exc:
            raise WorkflowError(WorkflowRefusalCode.INVALID_DEFINITION, f"Invalid {cls.__name__}: {exc}") from exc


def _dump_json(data: Any) -> bytes:
    return json.dumps(data, indent=2, sort_keys=True, allow_nan=False).encode("utf-8") + b"\n"


def canonical_digest(data: Any) -> str:
    """Return the deterministic SHA-256 hex digest of canonical JSON data."""
    try:
        encoded = json.dumps(data, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise WorkflowError(WorkflowRefusalCode.INVALID_DEFINITION, f"Non-canonical JSON payload: {exc}") from exc
    return hashlib.sha256(encoded).hexdigest()


def normalize_event_kind(kind: str) -> str:
    return _LEGACY_EVENT_ALIASES.get(kind, kind)


def _req_sha(value: object, field: str) -> str:
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
        _fail(WorkflowRefusalCode.INVALID_REVISION, f"{field!r} must be a 64-char SHA-256 hex digest.", field=field)
    return value


def _req_id(value: object, field: str) -> str:
    if not isinstance(value, str) or not _IDENT_RE.fullmatch(value) or len(value) > _MAX_NAME_CHARS:
        _fail(WorkflowRefusalCode.INVALID_DEFINITION, f"{field!r} must be a lowercase id <= {_MAX_NAME_CHARS} chars.", field=field)
    return value


def _req_str(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        _fail(WorkflowRefusalCode.INVALID_DEFINITION, f"{field!r} must be a non-empty string.", field=field)
    return value


def _req_int(value: object, field: str, *, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        _fail(WorkflowRefusalCode.INVALID_DEFINITION, f"{field!r} must be int >= {minimum}.", field=field)
    return value


def _req_bool(value: object, field: str) -> bool:
    if type(value) is not bool:
        _fail(WorkflowRefusalCode.INVALID_DEFINITION, f"{field!r} must be bool.", field=field)
    return value


def _deny_unknown(raw: Mapping[str, Any], allowed: Sequence[str], label: str) -> None:
    if extra := sorted(set(raw.keys()) - set(allowed)):
        _fail(WorkflowRefusalCode.INVALID_DEFINITION, f"{label} has unknown fields: {', '.join(extra)}.", label=label, unknown_fields=extra)


def _atomic_write(path: Path, data: bytes, *, immutable: bool = False) -> None:
    """Atomically write complete bytes with fsync; immutable mode uses os.link to prevent replacement."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    replaced = False
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        if immutable:
            try:
                os.link(tmp_name, path)
            except FileExistsError:
                if path.read_bytes() != data:
                    raise WorkflowError(WorkflowRefusalCode.REVISION_CONFLICT, f"Immutable file {path.name!r} holds different bytes.", context={"path": str(path)}) from None
        else:
            os.replace(tmp_name, path)
            replaced = True
    finally:
        if not replaced and os.path.exists(tmp_name):
            os.unlink(tmp_name)


def _atomic_write_replace(path: Path, data: bytes) -> None:
    _atomic_write(path, data, immutable=False)


def _scalar_eq(actual: Any, expected: bool | float | str) -> bool:
    if isinstance(expected, bool):
        return type(actual) is bool and actual is expected
    if type(expected) in (int, float):
        return type(actual) in (int, float) and math.isfinite(float(actual)) and actual == expected
    return type(actual) is str and actual == expected


@dataclass(frozen=True, slots=True)
class ScalarPredicate(_JsonModel):
    """Fail-closed scalar trigger predicate over a dotted event payload path."""

    field: str
    value: bool | float | str
    op: PredicateOp = PredicateOp.EQ

    def __post_init__(self) -> None:
        if not isinstance(self.field, str) or not _FIELD_RE.fullmatch(self.field):
            _fail(WorkflowRefusalCode.INVALID_DEFINITION, f"Invalid dotted predicate field {self.field!r}.")
        if not (isinstance(self.value, (bool, str)) or (type(self.value) in (int, float) and math.isfinite(float(self.value)))):
            _fail(WorkflowRefusalCode.INVALID_DEFINITION, "predicate.value requires a finite JSON scalar.")
        if self.op not in (PredicateOp.EQ, PredicateOp.NE) and (isinstance(self.value, bool) or type(self.value) not in (int, float)):
            _fail(WorkflowRefusalCode.INVALID_DEFINITION, f"Operator {self.op.value!r} requires a numeric threshold.")

    def evaluate(self, payload: Mapping[str, Any]) -> tuple[bool, Any, str]:
        cur: Any = payload
        for part in self.field.split("."):
            if not isinstance(cur, Mapping) or part not in cur:
                return False, None, "field_absent"
            cur = cur[part]
        if cur is None:
            return False, None, "field_unavailable"
        if isinstance(cur, (list, dict)):
            return False, cur, "compound_value_rejected"
        if self.op is PredicateOp.EQ:
            ok = _scalar_eq(cur, self.value)
            return ok, cur, "matched" if ok else "value_mismatch"
        if self.op is PredicateOp.NE:
            ok = not _scalar_eq(cur, self.value)
            return ok, cur, "matched" if ok else "value_equal"
        if isinstance(cur, bool) or type(cur) not in (int, float) or not math.isfinite(float(cur)):
            return False, cur, "non_numeric_or_non_finite_observed"
        obs, exp = float(cur), float(self.value)
        ok = {PredicateOp.GT: obs > exp, PredicateOp.GTE: obs >= exp, PredicateOp.LT: obs < exp, PredicateOp.LTE: obs <= exp}[self.op]
        return ok, cur, "matched" if ok else "threshold_unmet"

    @classmethod
    def from_payload(cls, raw: Mapping[str, Any]) -> ScalarPredicate:
        _deny_unknown(raw, ("field", "op", "value", "equals"), "predicate")
        if ("value" in raw) == ("equals" in raw):
            _fail(WorkflowRefusalCode.INVALID_DEFINITION, "Predicate needs exactly one of 'value' or 'equals'.")
        op_raw = raw.get("op", PredicateOp.EQ.value)
        try:
            op = PredicateOp(op_raw)
        except ValueError as exc:
            raise WorkflowError(WorkflowRefusalCode.INVALID_DEFINITION, f"Unknown predicate operator {op_raw!r}.") from exc
        return cls(raw.get("field", ""), raw["value"] if "value" in raw else raw["equals"], op)


@dataclass(frozen=True, slots=True)
class TriggerSpec(_JsonModel):
    on: str
    predicates: tuple[ScalarPredicate, ...] = ()
    allowed_sources: tuple[str, ...] = ()
    require_approved_probe: bool = True

    def __post_init__(self) -> None:
        normalized = normalize_event_kind(self.on)
        if normalized not in NATIVE_TRIGGER_SOURCES:
            _fail(WorkflowRefusalCode.INVALID_DEFINITION, f"Unsupported trigger event kind {self.on!r}.", event_kind=self.on)
        object.__setattr__(self, "on", normalized)
        for src in self.allowed_sources:
            _req_str(src, "trigger.allowed_sources[]")
        _req_bool(self.require_approved_probe, "trigger.require_approved_probe")

    @classmethod
    def from_payload(cls, raw: Mapping[str, Any]) -> TriggerSpec:
        _deny_unknown(raw, ("on", "predicates", "allowed_sources", "require_approved_probe"), "trigger")
        return cls(raw.get("on", ""), tuple(ScalarPredicate.from_payload(p) for p in raw.get("predicates", ())), tuple(raw.get("allowed_sources", ())), raw.get("require_approved_probe", True))


@dataclass(frozen=True, slots=True)
class WorkflowInputSpec(_JsonModel):
    name: str
    kind: str
    required: bool = True

    def __post_init__(self) -> None:
        _req_id(self.name, "input.name")
        _req_str(self.kind, "input.kind")
        _req_bool(self.required, "input.required")


@dataclass(frozen=True, slots=True)
class WorkflowStep(_JsonModel):
    step_id: str
    title: str
    owner_role: str
    depends_on: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        _req_id(self.step_id, "step.step_id")
        _req_str(self.title, "step.title")
        _req_id(self.owner_role, "step.owner_role")
        for dep in self.depends_on:
            _req_id(dep, "step.depends_on[]")


@dataclass(frozen=True, slots=True)
class StoppingConditions(_JsonModel):
    max_runs_per_workspace: int
    max_effects_per_run: int
    cooldown_seconds: int = 0
    stop_on_verdicts: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if _req_int(self.max_runs_per_workspace, "max_runs_per_workspace", minimum=1) > _MAX_RUNS_CAP:
            _fail(WorkflowRefusalCode.INVALID_DEFINITION, f"max_runs_per_workspace exceeds {_MAX_RUNS_CAP}.")
        if _req_int(self.max_effects_per_run, "max_effects_per_run", minimum=1) > _MAX_EFFECTS_CAP:
            _fail(WorkflowRefusalCode.INVALID_DEFINITION, f"max_effects_per_run exceeds {_MAX_EFFECTS_CAP}.")
        _req_int(self.cooldown_seconds, "cooldown_seconds", minimum=0)
        for v in self.stop_on_verdicts:
            _req_str(v, "stop_on_verdicts[]")


@dataclass(frozen=True, slots=True)
class RoleGrant(_JsonModel):
    role: str
    capabilities: tuple[str, ...]

    def __post_init__(self) -> None:
        _req_id(self.role, "role_grant.role")
        if not self.capabilities:
            _fail(WorkflowRefusalCode.INVALID_DEFINITION, f"Role grant {self.role!r} needs >= 1 capability.")
        for cap in self.capabilities:
            _req_str(cap, "role_grant.capabilities[]")


@dataclass(frozen=True, slots=True)
class WorkflowEffect(_JsonModel):
    """Review-only workflow effect. General machine actions are refused fail-closed."""

    effect_id: str
    kind: str
    target_role: str
    spec: Mapping[str, Any]

    def __post_init__(self) -> None:
        _req_id(self.effect_id, "effect.effect_id")
        _req_id(self.target_role, "effect.target_role")
        if self.kind in DISALLOWED_EFFECT_KINDS or self.kind not in ALLOWED_EFFECT_KINDS:
            _fail(WorkflowRefusalCode.DISALLOWED_MACHINE_ACTION, f"Disallowed workflow effect kind {self.kind!r}.", effect_id=self.effect_id, kind=self.kind)
        if not isinstance(self.spec, Mapping):
            _fail(WorkflowRefusalCode.INVALID_DEFINITION, "effect.spec must be a mapping.")
        canonical_digest(dict(self.spec))


@dataclass(frozen=True, slots=True)
class WorkflowDefinition:
    """Immutable, content-addressed Temper workflow definition."""

    workflow_id: str
    name: str
    goal: str
    inputs: tuple[WorkflowInputSpec, ...]
    trigger: TriggerSpec
    steps: tuple[WorkflowStep, ...]
    stopping_conditions: StoppingConditions
    role_grants: tuple[RoleGrant, ...]
    effects: tuple[WorkflowEffect, ...]
    origin: Mapping[str, Any]
    parent: str | None = None
    format: str = WORKFLOW_FORMAT

    def __post_init__(self) -> None:
        _req_id(self.workflow_id, "workflow_id")
        _req_str(self.name, "name")
        _req_str(self.goal, "goal")
        if self.format != WORKFLOW_FORMAT:
            _fail(WorkflowRefusalCode.INVALID_DEFINITION, f"Unsupported workflow format {self.format!r}.")
        if self.parent is not None:
            _req_sha(self.parent, "parent")
        if not self.steps or len(self.steps) > _MAX_STEPS:
            _fail(WorkflowRefusalCode.INVALID_DEFINITION, f"Workflow must declare 1..{_MAX_STEPS} steps.")
        seen: set[str] = set()
        for step in self.steps:
            if step.step_id in seen:
                _fail(WorkflowRefusalCode.INVALID_DEFINITION, f"Duplicate step_id {step.step_id!r}.")
            if bad := [d for d in step.depends_on if d not in seen]:
                _fail(WorkflowRefusalCode.INVALID_DEFINITION, f"Step {step.step_id!r} depends on unknown/later step {bad[0]!r}.")
            seen.add(step.step_id)
        if not self.effects:
            _fail(WorkflowRefusalCode.INVALID_DEFINITION, "Workflow requires at least one review-only effect.")
        if len(self.effects) > self.stopping_conditions.max_effects_per_run:
            _fail(WorkflowRefusalCode.EFFECT_LIMIT_EXCEEDED, "Declared effects exceed max_effects_per_run.", declared=len(self.effects), limit=self.stopping_conditions.max_effects_per_run)
        if not isinstance(self.origin, Mapping):
            _fail(WorkflowRefusalCode.INVALID_DEFINITION, "origin must be a mapping.")
        canonical_digest(dict(self.origin))

    def body_dict(self) -> dict[str, Any]:
        return _to_plain(self)
    def revision(self) -> str:
        return canonical_digest(self.body_dict())
    def to_document(self) -> dict[str, Any]:
        return (body := self.body_dict()) | {"revision": canonical_digest(body)}
    def with_revision_edits(self, *, name: str | None = None, goal: str | None = None, trigger: TriggerSpec | None = None, stopping_conditions: StoppingConditions | None = None, effects: tuple[WorkflowEffect, ...] | None = None, role_grants: tuple[RoleGrant, ...] | None = None) -> WorkflowDefinition:
        return replace(self, name=self.name if name is None else name, goal=self.goal if goal is None else goal, trigger=self.trigger if trigger is None else trigger, stopping_conditions=self.stopping_conditions if stopping_conditions is None else stopping_conditions, effects=self.effects if effects is None else effects, role_grants=self.role_grants if role_grants is None else role_grants, origin=dict(self.origin), parent=self.revision())

    @classmethod
    def from_document(cls, raw: Mapping[str, Any], *, verify_revision: bool = True) -> WorkflowDefinition:
        if not isinstance(raw, Mapping):
            _fail(WorkflowRefusalCode.INVALID_DEFINITION, "Workflow document must be an object.")
        _deny_unknown(raw, ("format", "workflow_id", "name", "goal", "parent", "origin", "inputs", "trigger", "steps", "stopping_conditions", "role_grants", "effects", "revision"), "workflow_document")
        definition = cls(
            format=raw.get("format", ""), workflow_id=raw.get("workflow_id", ""), name=raw.get("name", ""),
            goal=raw.get("goal", ""), parent=raw.get("parent"), origin=raw.get("origin", {}),
            inputs=tuple(WorkflowInputSpec.from_payload(x) for x in raw.get("inputs", ())),
            trigger=TriggerSpec.from_payload(raw.get("trigger", {})),
            steps=tuple(WorkflowStep.from_payload(x) for x in raw.get("steps", ())),
            stopping_conditions=StoppingConditions.from_payload(raw.get("stopping_conditions", {})),
            role_grants=tuple(RoleGrant.from_payload(x) for x in raw.get("role_grants", ())),
            effects=tuple(WorkflowEffect.from_payload(x) for x in raw.get("effects", ())),
        )
        if verify_revision:
            claimed = _req_sha(raw.get("revision"), "revision")
            if claimed != (actual := definition.revision()):
                _fail(WorkflowRefusalCode.INVALID_REVISION, "Workflow revision digest does not match body.", claimed=claimed, actual=actual)
        return definition


@dataclass(frozen=True, slots=True)
class ProbeApproval:
    approved: bool
    probe_digest: str
    approved_by: str
    workspace_id: str

    def __post_init__(self) -> None:
        _req_bool(self.approved, "probe.approved")
        _req_sha(self.probe_digest, "probe_digest")
        _req_str(self.approved_by, "approved_by")
        _req_str(self.workspace_id, "workspace_id")


@dataclass(frozen=True, slots=True)
class CommittedEvent:
    workspace_id: str
    run_id: str
    seq: int
    kind: str
    source: str
    payload: Mapping[str, Any]
    timestamp_seconds: int
    source_is_probe: bool = False
    probe_approval: ProbeApproval | None = None
    grant_workspace_id: str | None = None
    read_by_role: bool = True
    delivery_confirmed: bool = True
    delivery_sent_at_seconds: int | None = None
    delivery_deadline_seconds: int | None = None
    retracted: bool = False
    retraction_reason: str | None = None
    superseded_by_seq: int | None = None
    idempotency_key: str | None = None

    def __post_init__(self) -> None:
        for name in ("workspace_id", "run_id", "kind", "source"):
            _req_str(getattr(self, name), f"event.{name}")
        _req_int(self.seq, "event.seq", minimum=1)
        _req_int(self.timestamp_seconds, "event.timestamp_seconds", minimum=0)
        if not isinstance(self.payload, Mapping):
            _fail(WorkflowRefusalCode.INVALID_DEFINITION, "event.payload must be a mapping.")
        canonical_digest(dict(self.payload))

    @property
    def normalized_kind(self) -> str:
        return normalize_event_kind(self.kind)

    def payload_sha256(self) -> str:
        return canonical_digest(dict(self.payload))


@dataclass(frozen=True, slots=True)
class WorkspacePolicy:
    workspace_id: str
    granted_roles: Mapping[str, frozenset[str]]
    max_runs_per_workflow: int
    max_effects_per_run: int
    allowed_sources: frozenset[str] = frozenset()
    approved_probe_digests: frozenset[str] = frozenset()
    allow_experimental_ar_swarm: bool = False

    def __post_init__(self) -> None:
        _req_str(self.workspace_id, "workspace_policy.workspace_id")
        _req_int(self.max_runs_per_workflow, "max_runs_per_workflow", minimum=1)
        _req_int(self.max_effects_per_run, "max_effects_per_run", minimum=1)
        for d in self.approved_probe_digests:
            _req_sha(d, "approved_probe_digests[]")


def resolve_workspace_policy(definition: WorkflowDefinition, policy: WorkspacePolicy, *, grant_workspace_id: str | None = None) -> dict[str, Any]:
    """Resolve a workflow against the target workspace's own grants and resource limits."""
    if grant_workspace_id not in (None, policy.workspace_id):
        _fail(WorkflowRefusalCode.FOREIGN_WORKSPACE_GRANT, f"Grant for {grant_workspace_id!r} cannot run in {policy.workspace_id!r}.", grant_workspace_id=grant_workspace_id, target_workspace_id=policy.workspace_id)
    if missing := {g.role: lack for g in definition.role_grants if (lack := sorted(set(g.capabilities) - set(policy.granted_roles.get(g.role, frozenset()))))}:
        _fail(WorkflowRefusalCode.INSUFFICIENT_ROLE_GRANT, f"Workspace {policy.workspace_id!r} lacks required role grants.", workspace_id=policy.workspace_id, missing_grants=missing)
    max_runs = min(definition.stopping_conditions.max_runs_per_workspace, policy.max_runs_per_workflow)
    max_effects = min(definition.stopping_conditions.max_effects_per_run, policy.max_effects_per_run)
    if len(definition.effects) > max_effects:
        _fail(WorkflowRefusalCode.EFFECT_LIMIT_EXCEEDED, f"Effects ({len(definition.effects)}) exceed limit {max_effects}.", declared=len(definition.effects), effective_limit=max_effects)
    origin_ws = definition.origin.get("workspace_id")
    return {"workspace_id": policy.workspace_id, "origin_workspace_id": origin_ws, "cross_workspace_applied": origin_ws not in (None, policy.workspace_id), "effective_max_runs": max_runs, "effective_max_effects": max_effects, "resolved_grants": {g.role: sorted(g.capabilities) for g in definition.role_grants}}


def describe_save_as_workflow(definition: WorkflowDefinition) -> dict[str, Any]:
    """Build the canonical 'Save as workflow' summary accepted by UI and headless CLI."""
    return {"action": "save_as_workflow", "revision": definition.revision()} | definition.body_dict()


@dataclass(frozen=True, slots=True)
class WorkflowRunRecord(_JsonModel):
    workflow_run_id: str
    workflow_id: str
    revision: str
    workspace_id: str
    source_run_id: str
    event_seq: int | None
    event_kind: str
    event_source: str
    event_sha256: str
    invocation_mode: str
    status: AdmissionStatus
    reason: str
    timestamp_seconds: int
    effects: tuple[dict[str, Any], ...]
    effect_count: int
    predicate_results: tuple[dict[str, Any], ...]
    resolved_policy: Mapping[str, Any]
    input_status: str = "active"
    retraction_reason: str | None = None
    superseded_by_seq: int | None = None
    incurred_spend_usd_micros: int = 0
    cooldown_remaining_seconds: int = 0
    prior_fired_run_id: str | None = None
    delivery_receipt: Mapping[str, Any] | None = None

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> WorkflowRunRecord:
        base = {k: raw[k] for k in ("workflow_run_id", "workflow_id", "revision", "workspace_id", "source_run_id", "event_seq", "event_kind", "event_source", "event_sha256", "invocation_mode", "reason", "timestamp_seconds", "effect_count")}
        return cls(**base, status=AdmissionStatus(raw["status"]), effects=tuple(raw["effects"]), predicate_results=tuple(raw["predicate_results"]), resolved_policy=dict(raw["resolved_policy"]), input_status=raw.get("input_status", "active"), retraction_reason=raw.get("retraction_reason"), superseded_by_seq=raw.get("superseded_by_seq"), incurred_spend_usd_micros=raw.get("incurred_spend_usd_micros", 0), cooldown_remaining_seconds=raw.get("cooldown_remaining_seconds", 0), prior_fired_run_id=raw.get("prior_fired_run_id"), delivery_receipt=raw.get("delivery_receipt"))


@dataclass(frozen=True, slots=True)
class AdmissionDecision(_JsonModel):
    status: AdmissionStatus
    reason: str
    workflow_run_id: str | None
    revision: str
    deduplicated: bool
    effect_count: int
    record: WorkflowRunRecord | None


class WorkflowLedger:
    """Content-addressed, atomic on-disk store for workflow revisions and run records."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self._revisions_dir, self._runs_dir, self._state_path = self.root / "revisions", self.root / "runs", self.root / "ledger_state.json"

    def _read_json(self, path: Path, missing_code: WorkflowRefusalCode, label: str) -> dict[str, Any]:
        if not path.is_file():
            _fail(missing_code, f"{label} not found.")
        try:
            data = json.loads(path.read_bytes().decode("utf-8"))
        except (OSError, UnicodeError, ValueError) as exc:
            raise WorkflowError(WorkflowRefusalCode.LEDGER_CORRUPTED, f"{label} parse failed: {exc}") from exc
        if not isinstance(data, dict):
            _fail(WorkflowRefusalCode.LEDGER_CORRUPTED, f"{label} must be a JSON object.")
        return data

    def _read_state(self) -> dict[str, Any]:
        if not self._state_path.exists():
            return {"format": LEDGER_FORMAT, "workflow_id": None, "active_revision": None, "trigger_state": TriggerState.ACTIVE.value, "revisions": [], "transitions": [], "idempotency_index": {}, "run_ids": []}
        state = self._read_json(self._state_path, WorkflowRefusalCode.LEDGER_CORRUPTED, "ledger state")
        if state.get("format") != LEDGER_FORMAT:
            _fail(WorkflowRefusalCode.LEDGER_CORRUPTED, "Ledger state format mismatch.")
        return state

    def _write_state(self, state: Mapping[str, Any]) -> None:
        _atomic_write(self._state_path, _dump_json(state))
    def revision_path(self, revision: str) -> Path:
        return self._revisions_dir / f"{_req_sha(revision, 'revision')}.json"
    def run_path(self, workflow_run_id: str) -> Path:
        return self._runs_dir / f"{_req_str(workflow_run_id, 'workflow_run_id')}.json"

    def save_revision(self, definition: WorkflowDefinition, *, activate: bool = True, actor: str = "owner", reason: str = "save") -> dict[str, Any]:
        state = self._read_state()
        if state["workflow_id"] not in (None, definition.workflow_id):
            _fail(WorkflowRefusalCode.REVISION_CONFLICT, f"Ledger belongs to {state['workflow_id']!r}, not {definition.workflow_id!r}.")
        if definition.parent is not None and not self.revision_path(definition.parent).is_file():
            _fail(WorkflowRefusalCode.REVISION_NOT_FOUND, f"Parent revision {definition.parent} is absent.")
        doc = definition.to_document()
        rev = doc["revision"]
        path = self.revision_path(rev)
        _atomic_write(path, _dump_json(doc), immutable=True)
        state["workflow_id"] = definition.workflow_id
        if rev not in state["revisions"]:
            state["revisions"].append(rev)
        if activate or state["active_revision"] is None:
            state["transitions"].append({"action": reason, "actor": actor, "from": state["active_revision"], "to": rev})
            state["active_revision"] = rev
        self._write_state(state)
        return {"workflow_id": definition.workflow_id, "revision": rev, "parent": definition.parent, "active_revision": state["active_revision"], "path": str(path), "summary": describe_save_as_workflow(definition)}

    def get_revision(self, revision: str) -> WorkflowDefinition:
        doc = self._read_json(self.revision_path(revision), WorkflowRefusalCode.REVISION_NOT_FOUND, f"Revision {revision}")
        loaded = WorkflowDefinition.from_document(doc, verify_revision=True)
        if loaded.revision() != revision:
            _fail(WorkflowRefusalCode.INVALID_REVISION, f"Revision file {revision} hash mismatch.")
        return loaded

    def active_revision(self) -> str:
        if (rev := self._read_state()["active_revision"]) is None:
            _fail(WorkflowRefusalCode.REVISION_NOT_FOUND, "Ledger has no active workflow revision.")
        return rev

    def active_definition(self) -> WorkflowDefinition:
        return self.get_revision(self.active_revision())
    def list_revisions(self) -> tuple[str, ...]:
        return tuple(self._read_state()["revisions"])
    def trigger_state(self) -> TriggerState:
        return TriggerState(self._read_state()["trigger_state"])
    def transition_history(self) -> tuple[dict[str, Any], ...]:
        return tuple(self._read_state()["transitions"])

    def set_trigger_state(self, target: TriggerState, *, actor: str = "owner", reason: str = "") -> dict[str, Any]:
        state = self._read_state()
        prev = state["trigger_state"]
        state["trigger_state"] = target.value
        state["transitions"].append({"action": f"trigger_{target.value}", "actor": actor, "from": prev, "to": target.value, "reason": reason})
        self._write_state(state)
        return {"workflow_id": state["workflow_id"], "active_revision": state["active_revision"], "previous_state": prev, "trigger_state": target.value}

    def set_active_revision(self, target_revision: str, *, expected_active_revision: str, action: str, actor: str = "owner", reason: str = "") -> dict[str, Any]:
        _req_sha(expected_active_revision, "expected_active_revision")
        loaded = self.get_revision(target_revision)
        state = self._read_state()
        if (cur := state["active_revision"]) != expected_active_revision:
            _fail(WorkflowRefusalCode.STALE_REVISION, f"Active revision is {cur}, expected {expected_active_revision}.", current=cur, expected=expected_active_revision)
        state["active_revision"] = loaded.revision()
        state["transitions"].append({"action": action, "actor": actor, "from": cur, "to": loaded.revision(), "reason": reason})
        self._write_state(state)
        return {"action": action, "previous_revision": cur, "active_revision": loaded.revision(), "parent": loaded.parent}

    def record_run(self, key: str, record: WorkflowRunRecord) -> None:
        state = self._read_state()
        if (existing := state["idempotency_index"].get(key)) not in (None, record.workflow_run_id):
            _fail(WorkflowRefusalCode.DUPLICATE_CONFLICT, f"Idempotency key already bound to {existing!r}.")
        _atomic_write(self.run_path(record.workflow_run_id), _dump_json(record.to_dict()))
        state["idempotency_index"][key] = record.workflow_run_id
        if record.workflow_run_id not in state["run_ids"]:
            state["run_ids"].append(record.workflow_run_id)
        self._write_state(state)

    def update_run(self, record: WorkflowRunRecord) -> None:
        path = self.run_path(record.workflow_run_id)
        if not path.is_file():
            _fail(WorkflowRefusalCode.RUN_NOT_FOUND, f"Workflow run {record.workflow_run_id!r} not found.")
        _atomic_write(path, _dump_json(record.to_dict()))

    def lookup_idempotent_run(self, key: str) -> WorkflowRunRecord | None:
        run_id = self._read_state()["idempotency_index"].get(key)
        return None if run_id is None else self.open_run(run_id)
    def open_run(self, workflow_run_id: str) -> WorkflowRunRecord:
        return WorkflowRunRecord.from_dict(self._read_json(self.run_path(workflow_run_id), WorkflowRefusalCode.RUN_NOT_FOUND, f"Workflow run {workflow_run_id!r}"))
    def list_runs(self, *, workspace_id: str | None = None) -> tuple[WorkflowRunRecord, ...]:
        rows = (self.open_run(rid) for rid in self._read_state()["run_ids"])
        return tuple(r for r in rows if workspace_id is None or r.workspace_id == workspace_id)
    def snapshot_digests(self) -> dict[str, str]:
        return {} if not self.root.exists() else {p.relative_to(self.root).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(self.root.rglob("*")) if p.is_file()}


class WorkflowRuntime:
    """Live event-trigger admission engine backed by an atomic WorkflowLedger."""

    def __init__(self, ledger: WorkflowLedger) -> None:
        self.ledger = ledger

    def pause(self, *, actor: str = "owner", reason: str = "owner_paused") -> dict[str, Any]:
        return self.ledger.set_trigger_state(TriggerState.PAUSED, actor=actor, reason=reason)
    def resume(self, *, actor: str = "owner", reason: str = "owner_resumed") -> dict[str, Any]:
        return self.ledger.set_trigger_state(TriggerState.ACTIVE, actor=actor, reason=reason)

    def _dedup(self, key: str, event_sha: str) -> AdmissionDecision | None:
        if (existing := self.ledger.lookup_idempotent_run(key)) is None:
            return None
        if existing.event_sha256 != event_sha:
            _fail(WorkflowRefusalCode.DUPLICATE_CONFLICT, f"Retry for {existing.workflow_run_id!r} changed payload digest.")
        return AdmissionDecision(existing.status, existing.reason, existing.workflow_run_id, existing.revision, True, existing.effect_count, existing)

    def _auth(self, event: CommittedEvent, definition: WorkflowDefinition, policy: WorkspacePolicy) -> dict[str, Any]:
        resolved = resolve_workspace_policy(definition, policy, grant_workspace_id=event.grant_workspace_id)
        if event.source_is_probe and definition.trigger.require_approved_probe:
            ap = event.probe_approval
            if ap is None or not ap.approved or ap.workspace_id != policy.workspace_id or ap.probe_digest not in policy.approved_probe_digests:
                _fail(WorkflowRefusalCode.UNAPPROVED_PROBE, f"Unapproved probe {event.source!r} cannot trigger {definition.workflow_id!r}.", source=event.source, event_seq=event.seq)
        if (policy.allowed_sources and event.source not in policy.allowed_sources) or (definition.trigger.allowed_sources and event.source not in definition.trigger.allowed_sources):
            _fail(WorkflowRefusalCode.INELIGIBLE_EVENT, f"Source {event.source!r} is not allowed.", source=event.source)
        return resolved

    def admit_event(self, event: CommittedEvent, policy: WorkspacePolicy, *, revision: str | None = None) -> AdmissionDecision:
        """Admit a committed event idempotently, preserving original decision on retry."""
        if event.workspace_id != policy.workspace_id or event.grant_workspace_id not in (None, policy.workspace_id):
            _fail(WorkflowRefusalCode.FOREIGN_WORKSPACE_GRANT, f"Foreign workspace/grant refused for {policy.workspace_id!r}.")
        rev = self.ledger.active_revision() if revision is None else revision
        definition = self.ledger.get_revision(rev)
        event_sha = event.payload_sha256()
        key = canonical_digest({"mode": "event", "workspace_id": event.workspace_id, "source_run_id": event.run_id, "event_seq": event.seq, "revision": rev, "explicit_key": event.idempotency_key})
        if (exact := self._dedup(key, event_sha)) is not None:
            return exact
        if revision is None:
            for row in self.ledger.list_runs(workspace_id=event.workspace_id):
                if row.invocation_mode == "event" and row.source_run_id == event.run_id and row.event_seq == event.seq:
                    if row.event_sha256 != event_sha:
                        _fail(WorkflowRefusalCode.DUPLICATE_CONFLICT, f"Event seq={event.seq} disagrees with committed digest.")
                    return AdmissionDecision(row.status, row.reason, row.workflow_run_id, row.revision, True, row.effect_count, row)
        resolved = self._auth(event, definition, policy)
        if self.ledger.trigger_state() is TriggerState.PAUSED:
            return AdmissionDecision(AdmissionStatus.PAUSED, "trigger_paused", None, rev, False, 0, None)
        if len(self.ledger.list_runs(workspace_id=policy.workspace_id)) >= resolved["effective_max_runs"]:
            _fail(WorkflowRefusalCode.RUN_LIMIT_EXCEEDED, f"Workspace {policy.workspace_id!r} reached run limit {resolved['effective_max_runs']}.")
        run_id, preds = f"wfr-{key}", []
        status, reason, cd_rem, prior_id, emitted, delivery = AdmissionStatus.FIRED, "matched", 0, None, (), None
        if event.retracted:
            status, reason = AdmissionStatus.RETRACTED_INPUT, event.retraction_reason or "event_retracted"
        elif not event.read_by_role:
            status, reason = AdmissionStatus.UNREAD, "event_unread_by_role"
        elif event.normalized_kind != definition.trigger.on:
            status, reason = AdmissionStatus.PREDICATE_MISSED, "event_kind_mismatch"
        else:
            preds = [{"field": p.field, "op": p.op.value, "expected": p.value, "actual": obs, "matched": ok, "reason": pr} for p in definition.trigger.predicates for ok, obs, pr in (p.evaluate(event.payload),)]
            if any(not row["matched"] for row in preds):
                status, reason = AdmissionStatus.PREDICATE_MISSED, "predicate_unmet"
            else:
                cd = definition.stopping_conditions.cooldown_seconds
                prior = max((r for r in self.ledger.list_runs(workspace_id=policy.workspace_id) if r.workflow_id == definition.workflow_id and r.status in (AdmissionStatus.FIRED, AdmissionStatus.UNCONFIRMED_DELIVERY)), key=lambda r: r.timestamp_seconds, default=None)
                if cd > 0 and prior is not None and (elapsed := event.timestamp_seconds - prior.timestamp_seconds) < cd:
                    status, reason, cd_rem, prior_id = AdmissionStatus.COOLDOWN, "cooldown_active", cd - max(0, elapsed), prior.workflow_run_id
                else:
                    emitted = tuple(e.to_dict() for e in definition.effects)
                    delivery = {"confirmed": event.delivery_confirmed, "sent_at_seconds": event.timestamp_seconds if event.delivery_sent_at_seconds is None else event.delivery_sent_at_seconds, "deadline_seconds": event.delivery_deadline_seconds, "receipt_id": f"dlv-{canonical_digest({'run': run_id, 'seq': event.seq})}"}
                    if not event.delivery_confirmed:
                        status, reason = AdmissionStatus.UNCONFIRMED_DELIVERY, "delivery_unconfirmed"
        record = WorkflowRunRecord(run_id, definition.workflow_id, rev, policy.workspace_id, event.run_id, event.seq, event.normalized_kind, event.source, event_sha, "event", status, reason, event.timestamp_seconds, emitted, len(emitted), tuple(preds), resolved, "retracted" if event.retracted else "active", event.retraction_reason, event.superseded_by_seq, 0, cd_rem, prior_id, delivery)
        self.ledger.record_run(key, record)
        return AdmissionDecision(record.status, record.reason, record.workflow_run_id, record.revision, False, record.effect_count, record)

    def invoke_explicit(self, *, input_id: str, source_run_id: str, source: str, payload: Mapping[str, Any], policy: WorkspacePolicy, timestamp_seconds: int, revision: str | None = None, grant_workspace_id: str | None = None, event_seq: int | None = None) -> AdmissionDecision:
        _req_str(input_id, "input_id")
        rev = self.ledger.active_revision() if revision is None else revision
        definition = self.ledger.get_revision(rev)
        resolved = resolve_workspace_policy(definition, policy, grant_workspace_id=grant_workspace_id)
        payload_sha = canonical_digest(dict(payload))
        key = canonical_digest({"mode": "explicit", "workspace_id": policy.workspace_id, "source_run_id": source_run_id, "event_seq": event_seq, "revision": rev, "explicit_key": input_id})
        if (prior := self._dedup(key, payload_sha)) is not None:
            return prior
        if len(self.ledger.list_runs(workspace_id=policy.workspace_id)) >= resolved["effective_max_runs"]:
            _fail(WorkflowRefusalCode.RUN_LIMIT_EXCEEDED, f"Workspace {policy.workspace_id!r} reached run limit {resolved['effective_max_runs']}.")
        effects, run_id, ts = tuple(e.to_dict() for e in definition.effects), f"wfr-{key}", _req_int(timestamp_seconds, "timestamp_seconds", minimum=0)
        record = WorkflowRunRecord(run_id, definition.workflow_id, rev, policy.workspace_id, source_run_id, event_seq, definition.trigger.on, source, payload_sha, "explicit", AdmissionStatus.FIRED, "explicit_invocation", ts, effects, len(effects), (), resolved, delivery_receipt={"confirmed": True, "sent_at_seconds": ts, "deadline_seconds": None, "receipt_id": f"dlv-{canonical_digest({'run': run_id, 'input_id': input_id})}"})
        self.ledger.record_run(key, record)
        return AdmissionDecision(record.status, record.reason, record.workflow_run_id, record.revision, False, record.effect_count, record)

    def retract_event(self, *, workspace_id: str, source_run_id: str, event_seq: int, reason: str, superseded_by_seq: int | None = None) -> tuple[WorkflowRunRecord, ...]:
        _req_str(reason, "reason")
        affected: list[WorkflowRunRecord] = []
        for row in self.ledger.list_runs(workspace_id=workspace_id):
            if row.source_run_id == source_run_id and row.event_seq == event_seq:
                updated = replace(row, input_status="superseded" if superseded_by_seq is not None else "retracted", retraction_reason=reason, superseded_by_seq=superseded_by_seq)
                self.ledger.update_run(updated)
                affected.append(updated)
        return tuple(affected)

    def record_incurred_spend(self, workflow_run_id: str, spend_usd_micros: int) -> WorkflowRunRecord:
        delta = _req_int(spend_usd_micros, "spend_usd_micros", minimum=0)
        row = self.ledger.open_run(workflow_run_id)
        updated = replace(row, incurred_spend_usd_micros=row.incurred_spend_usd_micros + delta)
        self.ledger.update_run(updated)
        return updated
