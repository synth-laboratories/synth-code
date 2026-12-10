"""Typed managed training and sampling run contracts for Tinker and River (SYN-6605).

Distinct from GPU leases and the public inference fleet via
``ResourcePlane.MANAGED_TRAINING_SAMPLING``. Supports read-write **Tinker** runs
(LoRA checkpoints, packed updates, ``save_state`` vs ``save_weights_for_sampler``
compatibility, parallel sampling bindings, SHA-256 artifacts, cancel/settle
receipts) and strictly read-only **River** discovery (never reading secret values,
refusing all mutations fail-closed).
"""

from __future__ import annotations

import hashlib
import json
import re
import types
from collections.abc import Callable, Mapping
from dataclasses import MISSING, dataclass, fields, is_dataclass, replace
from enum import StrEnum
from typing import Any, Self, Union, get_args, get_origin, get_type_hints
from urllib.parse import urlsplit

from .limits import LIMITS

__all__ = [
    "ALLOWED_RUN_TRANSITIONS", "ARTIFACT_SCHEMA", "CHECKPOINT_SCHEMA",
    "MANAGED_RUN_SCHEMA", "RIVER_DISCOVERY_SCHEMA", "AccessMode", "CancelReceipt",
    "CheckpointOperation", "CheckpointType", "CredentialAvailability", "ManagedCheckpoint",
    "ManagedProvider", "ManagedRunError", "ManagedRunErrorCode", "ManagedRunRecord",
    "ManagedRunState", "MeasurementUnit", "ResourcePlane", "RetainedArtifact",
    "RiverDiscoveryRecord", "RunKind", "SettlementReceipt", "SettlementStatus",
    "TinkerPackingSpec", "UsageMeasurement", "discover_river_readonly",
]

MANAGED_RUN_SCHEMA = "synth.managed-run.v1"
CHECKPOINT_SCHEMA = "synth.managed-checkpoint.v1"
ARTIFACT_SCHEMA = "synth.managed-artifact.v1"
RIVER_DISCOVERY_SCHEMA = "synth.river-discovery.v1"

_ascii_ctrl = 32
_ascii_del = 127
_c1_ctrl_end = 159
_ID_MAX = LIMITS.rex_refusal_code_chars_max
_SHORT_MAX = LIMITS.provider_id_bytes_max
_BODY_MAX = LIMITS.user_message_bytes_max

_ANSI = ("\x1b", "\x9b", "\x9d")
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_ENV_VAR_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")
_SHA_RE = re.compile(r"^[0-9a-f]{64}$")
_UTC_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z$")
_SECRET_RE = re.compile(r"\b(?:Bearer\s+[A-Za-z0-9._-]{12,}|rvr_[A-Za-z0-9_-]{12,}|tnk_[A-Za-z0-9_-]{12,})\b")
_TINKER_ALGS = frozenset({"cispo", "gspo", "ppo_clipped", "reinforce", "jsd_distillation", "sampled_distillation", "sft"})


class ManagedRunErrorCode(StrEnum):
    INVALID_FIELD = "invalid_field"
    UNKNOWN_FIELDS = "unknown_fields"
    INVALID_SCHEMA = "invalid_schema"
    INVALID_DIGEST = "invalid_digest"
    INVALID_TRANSITION = "invalid_transition"
    INCOMPATIBLE_CHECKPOINT = "incompatible_checkpoint"
    READ_ONLY_PROVIDER = "read_only_provider"
    WRONG_RESOURCE_CLASS = "wrong_resource_class"
    INVALID_UNIT = "invalid_unit"
    INVALID_MEASUREMENT = "invalid_measurement"
    UNSAFE_PACKING_CONFIG = "unsafe_packing_config"
    MISSING_RECEIPT = "missing_receipt"
    PROVIDER_MISMATCH = "provider_mismatch"
    SCOPE_MISMATCH = "scope_mismatch"
    STALE_GENERATION = "stale_generation"
    SECRET_FORBIDDEN = "secret_forbidden"
    DUPLICATE_ID = "duplicate_id"


class ManagedRunError(ValueError):
    """Fail-closed typed error for managed training and sampling contracts."""

    def __init__(self, code: ManagedRunErrorCode, detail: str) -> None:
        self.code, self.detail = code, detail
        super().__init__(f"{code.value}: {detail}")


class ResourcePlane(StrEnum):
    """Explicitly excludes GPU leases and the public inference fleet."""

    MANAGED_TRAINING_SAMPLING = "managed_training_sampling"


class ManagedProvider(StrEnum):
    TINKER = "tinker"
    RIVER = "river"


class AccessMode(StrEnum):
    READ_WRITE = "read_write"
    READ_ONLY = "read_only"


class RunKind(StrEnum):
    TRAINING = "training"
    SAMPLING = "sampling"
    TRAINING_AND_SAMPLING = "training_and_sampling"


class ManagedRunState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    PAUSED = "paused"
    CANCELLING = "cancelling"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    IN_DOUBT = "in_doubt"


class CheckpointType(StrEnum):
    SAVE_STATE = "save_state"
    SAVE_WEIGHTS_FOR_SAMPLER = "save_weights_for_sampler"
    RIVER_CHECKPOINT_REF = "river_checkpoint_ref"


class CheckpointOperation(StrEnum):
    RESUME_TRAINING = "resume_training"
    BIND_SAMPLER = "bind_sampler"
    INSPECT_READONLY = "inspect_readonly"


class MeasurementUnit(StrEnum):
    TRAIN_TOKENS = "train_tokens"
    SAMPLE_TOKENS = "sample_tokens"
    OPTIMIZER_STEPS = "optimizer_steps"
    PACKED_GROUPS = "packed_groups"
    SAMPLER_SESSIONS = "sampler_sessions"
    WALL_SECONDS = "wall_seconds"
    USD_MICROS = "usd_micros"
    ARTIFACT_BYTES = "artifact_bytes"
    RIVER_STREAM_EVENTS = "river_stream_events"
    RIVER_CHECKPOINT_BYTES = "river_checkpoint_bytes"


class CredentialAvailability(StrEnum):
    PRESENT = "present"
    ABSENT = "absent"
    UNVERIFIED = "unverified"


class SettlementStatus(StrEnum):
    UNSETTLED = "unsettled"
    PENDING_LEDGER = "pending_ledger"
    SETTLED = "settled"
    IN_DOUBT = "in_doubt"


ALLOWED_RUN_TRANSITIONS: Mapping[ManagedRunState, frozenset[ManagedRunState]] = {
    ManagedRunState.QUEUED: frozenset({ManagedRunState.RUNNING, ManagedRunState.CANCELLING, ManagedRunState.CANCELLED, ManagedRunState.FAILED, ManagedRunState.IN_DOUBT}),
    ManagedRunState.RUNNING: frozenset({ManagedRunState.PAUSED, ManagedRunState.CANCELLING, ManagedRunState.COMPLETED, ManagedRunState.FAILED, ManagedRunState.IN_DOUBT}),
    ManagedRunState.PAUSED: frozenset({ManagedRunState.RUNNING, ManagedRunState.CANCELLING, ManagedRunState.CANCELLED, ManagedRunState.FAILED, ManagedRunState.IN_DOUBT}),
    ManagedRunState.CANCELLING: frozenset({ManagedRunState.CANCELLED, ManagedRunState.COMPLETED, ManagedRunState.FAILED, ManagedRunState.IN_DOUBT}),
    ManagedRunState.IN_DOUBT: frozenset({ManagedRunState.RUNNING, ManagedRunState.PAUSED, ManagedRunState.CANCELLING, ManagedRunState.COMPLETED, ManagedRunState.FAILED, ManagedRunState.CANCELLED}),
    ManagedRunState.COMPLETED: frozenset(),
    ManagedRunState.FAILED: frozenset(),
    ManagedRunState.CANCELLED: frozenset(),
}
_TERMINAL = frozenset({ManagedRunState.COMPLETED, ManagedRunState.FAILED, ManagedRunState.CANCELLED})
_PROVIDER_UNITS: Mapping[ManagedProvider, frozenset[MeasurementUnit]] = {
    ManagedProvider.TINKER: frozenset({MeasurementUnit.TRAIN_TOKENS, MeasurementUnit.SAMPLE_TOKENS, MeasurementUnit.OPTIMIZER_STEPS, MeasurementUnit.PACKED_GROUPS, MeasurementUnit.SAMPLER_SESSIONS, MeasurementUnit.WALL_SECONDS, MeasurementUnit.USD_MICROS, MeasurementUnit.ARTIFACT_BYTES}),
    ManagedProvider.RIVER: frozenset({MeasurementUnit.TRAIN_TOKENS, MeasurementUnit.SAMPLE_TOKENS, MeasurementUnit.WALL_SECONDS, MeasurementUnit.USD_MICROS, MeasurementUnit.RIVER_STREAM_EVENTS, MeasurementUnit.RIVER_CHECKPOINT_BYTES}),
}
_CKPT_CAPS: Mapping[CheckpointType, tuple[ManagedProvider, frozenset[CheckpointOperation]]] = {
    CheckpointType.SAVE_STATE: (ManagedProvider.TINKER, frozenset({CheckpointOperation.RESUME_TRAINING, CheckpointOperation.INSPECT_READONLY})),
    CheckpointType.SAVE_WEIGHTS_FOR_SAMPLER: (ManagedProvider.TINKER, frozenset({CheckpointOperation.BIND_SAMPLER, CheckpointOperation.INSPECT_READONLY})),
    CheckpointType.RIVER_CHECKPOINT_REF: (ManagedProvider.RIVER, frozenset({CheckpointOperation.INSPECT_READONLY})),
}
_ENUM_CODES: Mapping[type[StrEnum], ManagedRunErrorCode] = {
    ResourcePlane: ManagedRunErrorCode.WRONG_RESOURCE_CLASS,
    MeasurementUnit: ManagedRunErrorCode.INVALID_UNIT,
}


def _err(code: ManagedRunErrorCode, msg: str) -> ManagedRunError:
    return ManagedRunError(code, msg)


def _encode(val: Any) -> Any:
    if isinstance(val, StrEnum):
        return val.value
    if is_dataclass(val) and not isinstance(val, type):
        return {f.name: _encode(getattr(val, f.name)) for f in fields(val)}
    return [_encode(i) for i in val] if isinstance(val, tuple) else val


def _decode(hint: Any, val: Any, label: str) -> Any:
    origin = get_origin(hint)
    if origin in (Union, types.UnionType):
        args = [a for a in get_args(hint) if a is not type(None)]
        if val is None and type(None) in get_args(hint):
            return None
        return _decode(args[0], val, label) if len(args) == 1 else val
    if origin is tuple:
        if not isinstance(val, list):
            raise _err(ManagedRunErrorCode.INVALID_FIELD, f"{label} must be a list")
        return tuple(_decode(get_args(hint)[0], item, label) for item in val)
    if isinstance(hint, type) and issubclass(hint, StrEnum):
        return _enum(hint, val, label, code=_ENUM_CODES.get(hint))
    if isinstance(hint, type) and issubclass(hint, _StrictRecord):
        return hint.from_dict(val)
    return val


class _StrictRecord:
    __slots__ = ()

    def to_dict(self) -> dict[str, Any]:
        return _encode(self)

    @classmethod
    def from_dict(cls, raw: Any) -> Self:
        if not isinstance(raw, Mapping):
            raise _err(ManagedRunErrorCode.INVALID_FIELD, f"{cls.__name__} must be a mapping")
        dc_fields = fields(cls)  # type: ignore[arg-type]
        extra = sorted(str(k) for k in raw if k not in {f.name for f in dc_fields})
        if extra:
            raise _err(ManagedRunErrorCode.UNKNOWN_FIELDS, f"{cls.__name__} unknown: {', '.join(extra)}")
        hints = get_type_hints(cls)
        kw: dict[str, Any] = {}
        for f in dc_fields:
            if f.name in raw:
                kw[f.name] = _decode(hints[f.name], raw[f.name], f"{cls.__name__}.{f.name}")
            elif f.default is not MISSING:
                kw[f.name] = f.default
            elif f.default_factory is not MISSING:
                kw[f.name] = f.default_factory()
            else:
                raise _err(ManagedRunErrorCode.INVALID_FIELD, f"{cls.__name__}.{f.name} required")
        return cls(**kw)


def _text(value: Any, label: str, *, max_len: int = _SHORT_MAX) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > max_len:
        raise _err(ManagedRunErrorCode.INVALID_FIELD, f"{label} must be non-empty string <= {max_len}")
    if any(ch in value for ch in _ANSI) or any(ord(c) < _ascii_ctrl or _ascii_del <= ord(c) <= _c1_ctrl_end for c in value):
        raise _err(ManagedRunErrorCode.INVALID_FIELD, f"control/ANSI char forbidden in {label}")
    if _SECRET_RE.search(value):
        raise _err(ManagedRunErrorCode.SECRET_FORBIDDEN, f"secret-like value forbidden in {label}")
    return value


def _ident(value: Any, label: str) -> str:
    text = _text(value, label, max_len=_ID_MAX)
    if not _ID_RE.fullmatch(text):
        raise _err(ManagedRunErrorCode.INVALID_FIELD, f"{label} invalid identifier")
    return text


def _sha(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _SHA_RE.fullmatch(value):
        raise _err(ManagedRunErrorCode.INVALID_DIGEST, f"{label} must be 64 lowercase hex chars")
    return value


def _utc(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _UTC_RE.fullmatch(value):
        raise _err(ManagedRunErrorCode.INVALID_FIELD, f"{label} must be ISO-8601 UTC ending in Z")
    return value


def _int(value: Any, label: str, *, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise _err(ManagedRunErrorCode.INVALID_MEASUREMENT, f"{label} must be exact int >= {minimum}")
    return value


def _bool(value: Any, label: str) -> bool:
    if type(value) is not bool:
        raise _err(ManagedRunErrorCode.INVALID_FIELD, f"{label} must be exact bool")
    return value


def _enum(enum_cls: type[StrEnum], value: Any, label: str, *, code: ManagedRunErrorCode | None = None) -> Any:
    if isinstance(value, enum_cls):
        return value
    err_code = code or ManagedRunErrorCode.INVALID_FIELD
    if not isinstance(value, str):
        raise _err(err_code, f"{label} must be {enum_cls.__name__}")
    try:
        return enum_cls(value)
    except ValueError as exc:
        raise _err(err_code, f"{label} invalid value {value!r}") from exc


def _each(obj: object, prefix: str, fn: Callable[[Any, str], Any], *names: str, optional: bool = False) -> None:
    for k in names:
        v = getattr(obj, k)
        if not optional or v is not None:
            fn(v, f"{prefix}.{k}")


def _int_or_reason(value: Any, reason: Any, vlabel: str, rlabel: str) -> None:
    if value is None:
        _text(reason, rlabel, max_len=_ID_MAX)
    else:
        _int(value, vlabel)


@dataclass(frozen=True, slots=True)
class UsageMeasurement(_StrictRecord):
    """Explicit per-provider integer usage measurement; ``None`` never becomes ``0``."""

    name: str
    provider: ManagedProvider
    unit: MeasurementUnit
    value: int | None
    cap: int | None = None
    source: str = "provider_receipt"
    unavailable_reason: str | None = None

    def __post_init__(self) -> None:
        _ident(self.name, "measurement.name")
        _enum(ManagedProvider, self.provider, "measurement.provider")
        _enum(MeasurementUnit, self.unit, "measurement.unit", code=ManagedRunErrorCode.INVALID_UNIT)
        if self.unit not in _PROVIDER_UNITS[self.provider]:
            raise _err(ManagedRunErrorCode.INVALID_UNIT, f"{self.unit.value} invalid for {self.provider.value}")
        _text(self.source, "measurement.source", max_len=_ID_MAX)
        _each(self, "measurement", _int, "cap", optional=True)
        _int_or_reason(self.value, self.unavailable_reason, "measurement.value", "measurement.unavailable_reason")


@dataclass(frozen=True, slots=True)
class RetainedArtifact(_StrictRecord):
    """Content-addressed retained artifact pinned to an explicit SHA-256 digest."""

    schema: str
    artifact_id: str
    provider: ManagedProvider
    run_id: str
    kind: str
    uri: str
    sha256: str
    size_bytes: int | None
    created_at_utc: str
    step: int | None = None
    unavailable_size_reason: str | None = None

    def __post_init__(self) -> None:
        if self.schema != ARTIFACT_SCHEMA:
            raise _err(ManagedRunErrorCode.INVALID_SCHEMA, f"expected {ARTIFACT_SCHEMA}")
        _each(self, "artifact", _ident, "artifact_id", "run_id", "kind")
        _enum(ManagedProvider, self.provider, "artifact.provider")
        _text(self.uri, "artifact.uri")
        _sha(self.sha256, "artifact.sha256")
        _int_or_reason(self.size_bytes, self.unavailable_size_reason, "artifact.size_bytes", "artifact.unavailable_size_reason")
        _utc(self.created_at_utc, "artifact.created_at_utc")
        _each(self, "artifact", _int, "step", optional=True)


@dataclass(frozen=True, slots=True)
class ManagedCheckpoint(_StrictRecord):
    """Typed checkpoint enforcing ``save_state`` vs ``save_weights_for_sampler`` rules."""

    schema: str
    checkpoint_id: str
    provider: ManagedProvider
    checkpoint_type: CheckpointType
    run_id: str
    base_model: str
    step: int
    round_index: int
    sha256: str
    storage_path: str
    created_at_utc: str
    lora_rank: int | None = None
    parent_checkpoint_id: str | None = None
    size_bytes: int | None = None
    unavailable_size_reason: str | None = None
    stream_ref: str | None = None

    def __post_init__(self) -> None:
        if self.schema != CHECKPOINT_SCHEMA:
            raise _err(ManagedRunErrorCode.INVALID_SCHEMA, f"expected {CHECKPOINT_SCHEMA}")
        _each(self, "checkpoint", _ident, "checkpoint_id", "run_id")
        _enum(ManagedProvider, self.provider, "checkpoint.provider")
        _enum(CheckpointType, self.checkpoint_type, "checkpoint.checkpoint_type")
        expected_provider, _ = _CKPT_CAPS[self.checkpoint_type]
        if self.provider is not expected_provider:
            raise _err(ManagedRunErrorCode.PROVIDER_MISMATCH, f"{self.checkpoint_type.value} requires {expected_provider.value}")
        _each(self, "checkpoint", _text, "base_model", "storage_path")
        _each(self, "checkpoint", _int, "step", "round_index")
        _sha(self.sha256, "checkpoint.sha256")
        _utc(self.created_at_utc, "checkpoint.created_at_utc")
        if self.lora_rank is not None:
            _int(self.lora_rank, "checkpoint.lora_rank", minimum=1)
        _each(self, "checkpoint", _ident, "parent_checkpoint_id", optional=True)
        if self.parent_checkpoint_id == self.checkpoint_id:
            raise _err(ManagedRunErrorCode.INVALID_FIELD, "checkpoint cannot parent itself")
        _int_or_reason(self.size_bytes, self.unavailable_size_reason, "checkpoint.size_bytes", "checkpoint.unavailable_size_reason")
        _each(self, "checkpoint", _text, "stream_ref", optional=True)

    @property
    def compatible_operations(self) -> frozenset[CheckpointOperation]:
        return _CKPT_CAPS[self.checkpoint_type][1]

    def check_compatibility(
        self, operation: CheckpointOperation, *, expected_base_model: str | None = None,
        expected_lora_rank: int | None = None,
    ) -> None:
        """Fail closed when loading sampler weights as training state or crossing base models."""
        if operation not in self.compatible_operations:
            raise _err(ManagedRunErrorCode.INCOMPATIBLE_CHECKPOINT, f"{self.checkpoint_id} ({self.checkpoint_type.value}) forbids {operation.value}")
        if expected_base_model is not None and self.base_model != expected_base_model:
            raise _err(ManagedRunErrorCode.INCOMPATIBLE_CHECKPOINT, "checkpoint base_model mismatch")
        if expected_lora_rank is not None and self.lora_rank is not None and self.lora_rank != expected_lora_rank:
            raise _err(ManagedRunErrorCode.INCOMPATIBLE_CHECKPOINT, "checkpoint lora_rank mismatch")


@dataclass(frozen=True, slots=True)
class TinkerPackingSpec(_StrictRecord):
    """Packed update, LoRA, and parallel sampling seam for managed training and sampling."""

    algorithm: str
    groups_per_step: int
    max_steps_per_round: int
    contrast_workers: int
    lora_rank: int
    save_sampler_weights_per_round: bool = True
    objective_variant: str | None = None

    def __post_init__(self) -> None:
        if self.algorithm not in _TINKER_ALGS:
            raise _err(ManagedRunErrorCode.INVALID_FIELD, f"unknown Tinker algorithm {self.algorithm!r}")
        for k in ("groups_per_step", "max_steps_per_round", "contrast_workers", "lora_rank"):
            _int(getattr(self, k), f"tinker_spec.{k}", minimum=1)
        _bool(self.save_sampler_weights_per_round, "tinker_spec.save_sampler_weights_per_round")
        _each(self, "tinker_spec", _ident, "objective_variant", optional=True)

    @property
    def parallel_sampling_enabled(self) -> bool:
        return self.contrast_workers > 1

@dataclass(frozen=True, slots=True)
class CancelReceipt(_StrictRecord):
    """Explicit cancellation receipt separating requested stop from terminal confirmation."""

    receipt_id: str
    requested_at_utc: str
    actor_id: str
    reason: str
    generation: int
    terminal_confirmed: bool
    confirmed_at_utc: str | None = None
    provider_cancel_ref: str | None = None
    in_doubt: bool = False

    def __post_init__(self) -> None:
        _each(self, "cancel_receipt", _ident, "receipt_id", "actor_id")
        _utc(self.requested_at_utc, "cancel_receipt.requested_at_utc")
        _text(self.reason, "cancel_receipt.reason", max_len=_BODY_MAX)
        _int(self.generation, "cancel_receipt.generation", minimum=1)
        _each(self, "cancel_receipt", _bool, "terminal_confirmed", "in_doubt")
        if self.terminal_confirmed and self.in_doubt:
            raise _err(ManagedRunErrorCode.INVALID_FIELD, "cannot be both terminal_confirmed and in_doubt")
        if self.terminal_confirmed:
            _utc(self.confirmed_at_utc, "cancel_receipt.confirmed_at_utc")
            _ident(self.provider_cancel_ref, "cancel_receipt.provider_cancel_ref")
        else:
            _each(self, "cancel_receipt", _utc, "confirmed_at_utc", optional=True)
            _each(self, "cancel_receipt", _ident, "provider_cancel_ref", optional=True)


@dataclass(frozen=True, slots=True)
class SettlementReceipt(_StrictRecord):
    """Explicit settlement receipt keeping missing cost distinct from measured zero."""

    receipt_id: str
    recorded_at_utc: str
    status: SettlementStatus
    cost_usd_micros: int | None
    unavailable_cost_reason: str | None = None
    provider_ledger_id: str | None = None
    ledger_digest_sha256: str | None = None
    unpriced_ops: int = 0

    def __post_init__(self) -> None:
        _ident(self.receipt_id, "settlement.receipt_id")
        _utc(self.recorded_at_utc, "settlement.recorded_at_utc")
        _enum(SettlementStatus, self.status, "settlement.status")
        _int(self.unpriced_ops, "settlement.unpriced_ops")
        _int_or_reason(self.cost_usd_micros, self.unavailable_cost_reason, "settlement.cost_usd_micros", "settlement.unavailable_cost_reason")
        if self.status is SettlementStatus.SETTLED:
            if self.cost_usd_micros is None:
                raise _err(ManagedRunErrorCode.MISSING_RECEIPT, "settled receipt requires integer cost_usd_micros")
            _ident(self.provider_ledger_id, "settlement.provider_ledger_id")
            _sha(self.ledger_digest_sha256, "settlement.ledger_digest_sha256")
        else:
            _each(self, "settlement", _ident, "provider_ledger_id", optional=True)
            _each(self, "settlement", _sha, "ledger_digest_sha256", optional=True)


@dataclass(frozen=True, slots=True)
class RiverDiscoveryRecord(_StrictRecord):
    """Read-only River provider identification and credential availability metadata."""

    schema: str
    provider_id: str
    workspace_id: str
    project_id: str
    discovery_endpoint: str
    credential_env_var: str
    credential_availability: CredentialAvailability
    discovered_at_utc: str
    run_ids: tuple[str, ...]
    stream_refs: tuple[str, ...]
    checkpoint_refs: tuple[str, ...]
    access_mode: AccessMode = AccessMode.READ_ONLY

    def __post_init__(self) -> None:
        if self.schema != RIVER_DISCOVERY_SCHEMA:
            raise _err(ManagedRunErrorCode.INVALID_SCHEMA, f"expected {RIVER_DISCOVERY_SCHEMA}")
        _each(self, "river", _ident, "provider_id", "workspace_id", "project_id")
        p = urlsplit(_text(self.discovery_endpoint, "river.discovery_endpoint"))
        if p.scheme != "https" or not p.netloc or p.username or p.password or p.query or p.fragment:
            raise _err(ManagedRunErrorCode.INVALID_FIELD, "river.discovery_endpoint must be clean https")
        if not isinstance(self.credential_env_var, str) or not _ENV_VAR_RE.fullmatch(self.credential_env_var):
            raise _err(ManagedRunErrorCode.INVALID_FIELD, "river.credential_env_var must be an env var name")
        _enum(CredentialAvailability, self.credential_availability, "river.credential_availability")
        _utc(self.discovered_at_utc, "river.discovered_at_utc")
        if self.access_mode is not AccessMode.READ_ONLY:
            raise _err(ManagedRunErrorCode.READ_ONLY_PROVIDER, "River discovery must stay read_only")
        for label in ("run_ids", "stream_refs", "checkpoint_refs"):
            items = getattr(self, label)
            if not isinstance(items, tuple):
                raise _err(ManagedRunErrorCode.INVALID_FIELD, f"river.{label} must be a tuple")
            for item in items:
                _text(item, f"river.{label}")


def discover_river_readonly(payload: Mapping[str, Any], *, env: Mapping[str, str] | None = None) -> RiverDiscoveryRecord:
    """Validate read-only River discovery metadata; inspects only boolean env presence."""
    if not isinstance(payload, Mapping):
        raise _err(ManagedRunErrorCode.INVALID_FIELD, "RiverDiscoveryPayload must be a mapping")
    data = dict(payload)
    if env is not None:
        env_var = data.get("credential_env_var")
        if not isinstance(env_var, str) or not _ENV_VAR_RE.fullmatch(env_var):
            raise _err(ManagedRunErrorCode.INVALID_FIELD, "river.credential_env_var invalid")
        present = bool(env.get(env_var, "").strip())
        data["credential_availability"] = (CredentialAvailability.PRESENT if present else CredentialAvailability.ABSENT).value
    return RiverDiscoveryRecord.from_dict(data)


@dataclass(frozen=True, slots=True)
class ManagedRunRecord(_StrictRecord):
    """Provider-agnostic managed training and sampling run record (Tinker / River)."""

    schema: str
    resource_plane: ResourcePlane
    run_id: str
    provider: ManagedProvider
    access_mode: AccessMode
    run_kind: RunKind
    workspace_id: str
    project_id: str
    base_model: str
    state: ManagedRunState
    generation: int
    created_at_utc: str
    updated_at_utc: str
    cost_usd_micros: int | None
    cost_cap_usd_micros: int | None = None
    unavailable_cost_reason: str | None = None
    measurements: tuple[UsageMeasurement, ...] = ()
    checkpoints: tuple[ManagedCheckpoint, ...] = ()
    artifacts: tuple[RetainedArtifact, ...] = ()
    tinker_spec: TinkerPackingSpec | None = None
    river_stream_ref: str | None = None
    active_resume_checkpoint_id: str | None = None
    active_sampler_checkpoint_id: str | None = None
    cancel_receipt: CancelReceipt | None = None
    settlement_receipt: SettlementReceipt | None = None
    reason_code: str | None = None

    def __post_init__(self) -> None:
        if self.schema != MANAGED_RUN_SCHEMA:
            raise _err(ManagedRunErrorCode.INVALID_SCHEMA, f"expected {MANAGED_RUN_SCHEMA}")
        _enum(ResourcePlane, self.resource_plane, "run.resource_plane", code=ManagedRunErrorCode.WRONG_RESOURCE_CLASS)
        _each(self, "run", _ident, "run_id", "workspace_id", "project_id")
        _enum(ManagedProvider, self.provider, "run.provider")
        _enum(AccessMode, self.access_mode, "run.access_mode")
        _enum(RunKind, self.run_kind, "run.run_kind")
        _enum(ManagedRunState, self.state, "run.state")
        _text(self.base_model, "run.base_model")
        _int(self.generation, "run.generation", minimum=1)
        _each(self, "run", _utc, "created_at_utc", "updated_at_utc")
        _each(self, "run", _int, "cost_cap_usd_micros", optional=True)
        _int_or_reason(self.cost_usd_micros, self.unavailable_cost_reason, "run.cost_usd_micros", "run.unavailable_cost_reason")
        if self.provider is ManagedProvider.RIVER:
            if self.access_mode is not AccessMode.READ_ONLY:
                raise _err(ManagedRunErrorCode.READ_ONLY_PROVIDER, "River runs are strictly read_only")
            if self.tinker_spec is not None:
                raise _err(ManagedRunErrorCode.PROVIDER_MISMATCH, "River run cannot carry tinker_spec")
        elif self.run_kind in (RunKind.TRAINING, RunKind.TRAINING_AND_SAMPLING) and self.tinker_spec is None:
            raise _err(ManagedRunErrorCode.INVALID_FIELD, "Tinker training run requires tinker_spec")
        _each(self, "run", _text, "river_stream_ref", optional=True)
        _each(self, "run", _ident, "reason_code", optional=True)
        for m in self.measurements:
            if m.provider is not self.provider:
                raise _err(ManagedRunErrorCode.PROVIDER_MISMATCH, f"measurement {m.name} provider mismatch")
        ckpt_map = self._index_unique(self.checkpoints, "checkpoint_id", "checkpoint")
        self._index_unique(self.artifacts, "artifact_id", "artifact")
        lora = None if self.tinker_spec is None else self.tinker_spec.lora_rank
        for ckpt_id, op in ((self.active_resume_checkpoint_id, CheckpointOperation.RESUME_TRAINING), (self.active_sampler_checkpoint_id, CheckpointOperation.BIND_SAMPLER)):
            if ckpt_id is not None:
                if (found := ckpt_map.get(ckpt_id)) is None:
                    raise _err(ManagedRunErrorCode.INCOMPATIBLE_CHECKPOINT, f"checkpoint {ckpt_id} not registered")
                found.check_compatibility(op, expected_base_model=self.base_model, expected_lora_rank=lora)
        if self.state is ManagedRunState.CANCELLED and (self.cancel_receipt is None or not self.cancel_receipt.terminal_confirmed):
            raise _err(ManagedRunErrorCode.MISSING_RECEIPT, "cancelled state requires terminal_confirmed cancel_receipt")

    def _index_unique(self, items: tuple[Any, ...], id_attr: str, label: str) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for item in items:
            key = getattr(item, id_attr)
            if item.provider is not self.provider:
                raise _err(ManagedRunErrorCode.PROVIDER_MISMATCH, f"{label} {key} provider mismatch")
            if item.run_id != self.run_id:
                raise _err(ManagedRunErrorCode.SCOPE_MISMATCH, f"{label} {key} belongs to a different run")
            if key in out:
                raise _err(ManagedRunErrorCode.DUPLICATE_ID, f"duplicate {label} {key}")
            out[key] = item
        return out

    def _guard(self, expected_generation: int, target: ManagedRunState | None = None) -> None:
        if self.access_mode is AccessMode.READ_ONLY:
            raise _err(ManagedRunErrorCode.READ_ONLY_PROVIDER, f"mutation refused on read-only {self.provider.value}")
        if _int(expected_generation, "expected_generation", minimum=1) != self.generation:
            raise _err(ManagedRunErrorCode.STALE_GENERATION, f"expected gen {expected_generation}, got {self.generation}")
        if target is not None and target not in ALLOWED_RUN_TRANSITIONS[self.state]:
            raise _err(ManagedRunErrorCode.INVALID_TRANSITION, f"illegal {self.state.value} -> {target.value}")

    def transition(self, target: ManagedRunState, *, expected_generation: int, updated_at_utc: str, reason_code: str | None = None, settlement_receipt: SettlementReceipt | None = None) -> ManagedRunRecord:
        self._guard(expected_generation)
        if target in (ManagedRunState.CANCELLING, ManagedRunState.CANCELLED):
            raise _err(ManagedRunErrorCode.MISSING_RECEIPT, "use request_cancel / confirm_cancel with CancelReceipt")
        self._guard(expected_generation, target)
        cost, unavail = self.cost_usd_micros, self.unavailable_cost_reason
        if settlement_receipt is not None and settlement_receipt.cost_usd_micros is not None:
            cost, unavail = settlement_receipt.cost_usd_micros, None
        return replace(self, state=target, generation=self.generation + 1, updated_at_utc=updated_at_utc, reason_code=reason_code, cost_usd_micros=cost, unavailable_cost_reason=unavail, settlement_receipt=self.settlement_receipt if settlement_receipt is None else settlement_receipt)

    def request_cancel(self, *, expected_generation: int, receipt: CancelReceipt, updated_at_utc: str) -> ManagedRunRecord:
        self._guard(expected_generation, ManagedRunState.CANCELLING)
        if receipt.generation != self.generation:
            raise _err(ManagedRunErrorCode.STALE_GENERATION, "cancel receipt generation mismatch")
        if receipt.terminal_confirmed:
            raise _err(ManagedRunErrorCode.INVALID_FIELD, "request_cancel expects unconfirmed receipt")
        return replace(self, state=ManagedRunState.CANCELLING, generation=self.generation + 1, updated_at_utc=updated_at_utc, cancel_receipt=receipt, reason_code="cancel_requested")

    def confirm_cancel(self, *, expected_generation: int, receipt: CancelReceipt, updated_at_utc: str, settlement_receipt: SettlementReceipt | None = None) -> ManagedRunRecord:
        self._guard(expected_generation, ManagedRunState.CANCELLED)
        if not receipt.terminal_confirmed:
            raise _err(ManagedRunErrorCode.MISSING_RECEIPT, "confirm_cancel requires terminal_confirmed")
        if receipt.generation != self.generation:
            raise _err(ManagedRunErrorCode.STALE_GENERATION, "cancel receipt generation mismatch")
        cost, unavail = self.cost_usd_micros, self.unavailable_cost_reason
        if settlement_receipt is not None and settlement_receipt.cost_usd_micros is not None:
            cost, unavail = settlement_receipt.cost_usd_micros, None
        return replace(
            self, state=ManagedRunState.CANCELLED, generation=self.generation + 1,
            updated_at_utc=updated_at_utc, cancel_receipt=receipt,
            reason_code="cancelled_confirmed", cost_usd_micros=cost, unavailable_cost_reason=unavail,
            settlement_receipt=self.settlement_receipt if settlement_receipt is None else settlement_receipt,
        )

    def mark_in_doubt(self, *, expected_generation: int, updated_at_utc: str, reason_code: str) -> ManagedRunRecord:
        self._guard(expected_generation, ManagedRunState.IN_DOUBT)
        return replace(self, state=ManagedRunState.IN_DOUBT, generation=self.generation + 1, updated_at_utc=updated_at_utc, reason_code=reason_code)

    def settle(self, *, expected_generation: int, receipt: SettlementReceipt, updated_at_utc: str) -> ManagedRunRecord:
        self._guard(expected_generation)
        if self.state not in _TERMINAL and receipt.status is SettlementStatus.SETTLED:
            raise _err(ManagedRunErrorCode.INVALID_TRANSITION, "settled receipt requires terminal run state")
        cost = self.cost_usd_micros if receipt.cost_usd_micros is None else receipt.cost_usd_micros
        return replace(self, generation=self.generation + 1, updated_at_utc=updated_at_utc, settlement_receipt=receipt, cost_usd_micros=cost, unavailable_cost_reason=receipt.unavailable_cost_reason if cost is None else None)

    def register_checkpoint(self, checkpoint: ManagedCheckpoint, *, expected_generation: int, updated_at_utc: str) -> ManagedRunRecord:
        self._guard(expected_generation)
        if checkpoint.run_id != self.run_id:
            raise _err(ManagedRunErrorCode.SCOPE_MISMATCH, "checkpoint run_id mismatch")
        return replace(self, generation=self.generation + 1, updated_at_utc=updated_at_utc, checkpoints=(*self.checkpoints, checkpoint))

    def bind_resume_checkpoint(self, checkpoint_id: str, *, expected_generation: int, updated_at_utc: str) -> ManagedRunRecord:
        self._guard(expected_generation)
        return replace(self, generation=self.generation + 1, updated_at_utc=updated_at_utc, active_resume_checkpoint_id=checkpoint_id)

    def bind_sampler_checkpoint(self, checkpoint_id: str, *, expected_generation: int, updated_at_utc: str) -> ManagedRunRecord:
        self._guard(expected_generation)
        return replace(self, generation=self.generation + 1, updated_at_utc=updated_at_utc, active_sampler_checkpoint_id=checkpoint_id)

    def register_artifact(self, artifact: RetainedArtifact, *, expected_generation: int, updated_at_utc: str) -> ManagedRunRecord:
        self._guard(expected_generation)
        if artifact.run_id != self.run_id:
            raise _err(ManagedRunErrorCode.SCOPE_MISMATCH, "artifact run_id mismatch")
        return replace(self, generation=self.generation + 1, updated_at_utc=updated_at_utc, artifacts=(*self.artifacts, artifact))

    def contract_digest_sha256(self) -> str:
        return hashlib.sha256(json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")).hexdigest()
