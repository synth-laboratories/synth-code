"""Frozen runtime operation contract v1 (SYN-6385 design section 5).

The single source for the plan reply a pack worker sends, the closed operation
table, the project-phase ``operation_result`` shapes and the typed refusal
codes. Host and packs both import it, so it stays pure standard library.
"""

from __future__ import annotations

import enum
import json
import math
import re
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from .backend_process import BackendRefused

__all__ = (
    "CONTRACT_VERSION",
    "FORBIDDEN_FIELDS",
    "HARBOR_STATES",
    "MAX_CHECKPOINTS",
    "MAX_EVENTS",
    "MAX_FRAME_BYTES",
    "MAX_HARBOR_TASKS",
    "MAX_REPLY_BYTES",
    "OPS",
    "OPS_BY_VERB",
    "Approval",
    "ArgSpec",
    "Effect",
    "HarborCounts",
    "HarborJobValue",
    "HarborRollout",
    "HarborRolloutsValue",
    "OpSpec",
    "Operation",
    "OperationResult",
    "PlanReply",
    "Resource",
    "RolloutCheckpointsValue",
    "RolloutEvent",
    "RolloutEventsValue",
    "RolloutValue",
    "RuntimeOpRefused",
    "RuntimeRefusalCode",
    "canonical_json",
    "decode_frame",
    "parse_operation",
    "parse_operation_result",
    "parse_plan_reply",
    "rollout_job_id",
)

CONTRACT_VERSION = 1
MAX_FRAME_BYTES = 32 * 1024
MAX_REPLY_BYTES = 256 * 1024
MAX_EVENTS = 32
MAX_CHECKPOINTS = 32
MAX_HARBOR_TASKS = 8
MAX_EVENT_KIND_CHARS = 128
MAX_EVENT_MESSAGE_CHARS = 512
MAX_STATUS_CHARS = 64
MAX_TRIAL_CHARS = 256
MIN_SEED = -(1 << 31)
MAX_SEED = (1 << 31) - 1
MAX_AFTER = (1 << 53) - 1

FORBIDDEN_FIELDS = frozenset(
    {"runtime_id", "endpoint", "url", "credential", "effect_id"}
)
HARBOR_STATES = frozenset(
    {"queued", "running", "cancel_requested", "succeeded", "failed", "cancelled"}
)
HARBOR_AGENTS = frozenset({"nop", "oracle"})
_COUNT_KEYS = ("total", "completed", "errored", "cancelled", "running", "pending")

_TASK_INSTANCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,191}")
_CHECKPOINT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}")
# A service-reported checkpoint id (Counter 0.5.0 mints ``ckpt_<hex>``).
_SERVICE_CHECKPOINT = re.compile(r"ckpt_[0-9a-f]{1,64}")
# Same pattern as the Harbor backend's _DATASET.
_DATASET = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}(?:/[A-Za-z0-9][A-Za-z0-9_.-]{0,63})?@[0-9][0-9A-Za-z_.-]{0,63}"
)
# Owned ids are only shape-checked here; ownership is the host ledger's job.
_ROLLOUT_ID = re.compile(r"sc-[0-9a-f]{40}")
_HARBOR_JOB = re.compile(r"[0-9a-f]{32}")
_ROLLOUT_NAMESPACE = "synth-containers/rollout/"


class RuntimeRefusalCode(enum.StrEnum):
    OP_UNLISTED = "runtime_op_unlisted"
    OP_INVALID = "runtime_op_invalid"
    IDENTITY_FORGED = "runtime_identity_forged"
    UNREGISTERED = "runtime_unregistered"
    REVOKED = "runtime_revoked"
    RESOURCE_NOT_OWNED = "runtime_resource_not_owned"
    APPROVAL_REQUIRED = "runtime_approval_required"
    EFFECT_CONFLICT = "runtime_effect_conflict"
    EFFECT_IN_DOUBT = "runtime_effect_in_doubt"
    FORK_UNSUPPORTED = "runtime_fork_unsupported"
    UNAVAILABLE = "runtime_unavailable"
    REFUSED = "runtime_refused"
    NOT_FOUND = "runtime_not_found"
    UNAUTHORIZED = "runtime_unauthorized"
    REPLY_INVALID = "runtime_reply_invalid"
    REPLY_TOO_LARGE = "runtime_reply_too_large"
    LEDGER_UNAVAILABLE = "runtime_ledger_unavailable"
    SANDBOX_NETWORK_DENIED = "plugin_sandbox_network_denied"


class RuntimeOpRefused(BackendRefused):
    """A typed ``service:"plugins"`` refusal whose stage is the op (or the frame)."""

    def __init__(self, code: RuntimeRefusalCode, stage: str, cause: str):
        super().__init__(code.value, stage, cause)
        self.refusal_code = code


class Approval(enum.StrEnum):
    READ = "read"
    MUTATE = "mutate"


class Effect(enum.StrEnum):
    NONE = "none"
    RECEIPTED = "receipted"
    REPLAYED = "replayed"


# --- argument validators ---------------------------------------------------------------------


def _is_int(value: object) -> bool:
    return type(value) is int


def _pattern(regex: re.Pattern[str]) -> Callable[[object], bool]:
    return lambda value: type(value) is str and regex.fullmatch(value) is not None


def _int_range(low: int, high: int) -> Callable[[object], bool]:
    return lambda value: _is_int(value) and low <= value <= high  # type: ignore[operator]


def _member(choices: frozenset[str]) -> Callable[[object], bool]:
    return lambda value: type(value) is str and value in choices


@dataclass(frozen=True, slots=True)
class ArgSpec:
    name: str
    check: Callable[[object], bool]
    required: bool = True
    default: object = None


@dataclass(frozen=True, slots=True)
class OpSpec:
    op: str
    pack: str
    verb: str
    approval: Approval
    args: tuple[ArgSpec, ...]

    @property
    def effectful(self) -> bool:
        return self.approval is Approval.MUTATE


_ROLLOUT_ARG = ArgSpec("rollout_id", _pattern(_ROLLOUT_ID))
_JOB_ARG = ArgSpec("job", _pattern(_HARBOR_JOB))

OPS: Mapping[str, OpSpec] = {
    spec.op: spec
    for spec in (
        OpSpec(
            "counter.start",
            "containers",
            "start",
            Approval.MUTATE,
            (
                ArgSpec("task_instance_id", _pattern(_TASK_INSTANCE)),
                ArgSpec("seed", _int_range(MIN_SEED, MAX_SEED), required=False),
            ),
        ),
        OpSpec("counter.get", "containers", "attach", Approval.READ, (_ROLLOUT_ARG,)),
        OpSpec(
            "counter.events",
            "containers",
            "logs",
            Approval.READ,
            (
                _ROLLOUT_ARG,
                ArgSpec("after", _int_range(0, MAX_AFTER), required=False, default=0),
            ),
        ),
        OpSpec(
            "counter.checkpoints",
            "containers",
            "checkpoints",
            Approval.READ,
            (_ROLLOUT_ARG,),
        ),
        OpSpec(
            "counter.terminate", "containers", "stop", Approval.MUTATE, (_ROLLOUT_ARG,)
        ),
        OpSpec(
            "counter.fork",
            "containers",
            "fork",
            Approval.MUTATE,
            (_ROLLOUT_ARG, ArgSpec("checkpoint_id", _pattern(_CHECKPOINT))),
        ),
        OpSpec(
            "harbor.submit",
            "harbor",
            "launch",
            Approval.MUTATE,
            (
                ArgSpec("dataset", _pattern(_DATASET)),
                ArgSpec("agent", _member(HARBOR_AGENTS)),
                ArgSpec("tasks", _int_range(1, MAX_HARBOR_TASKS)),
            ),
        ),
        OpSpec("harbor.get", "harbor", "reattach", Approval.READ, (_JOB_ARG,)),
        OpSpec("harbor.rollouts", "harbor", "follow", Approval.READ, (_JOB_ARG,)),
        OpSpec("harbor.cancel", "harbor", "cancel", Approval.MUTATE, (_JOB_ARG,)),
    )
}
OPS_BY_VERB: Mapping[tuple[str, str], OpSpec] = {
    (s.pack, s.verb): s for s in OPS.values()
}


# --- canonical frames ------------------------------------------------------------------------


def canonical_json(value: object) -> bytes:
    """Canonical encoding: sorted keys, compact separators, no NaN or Infinity."""
    try:
        text = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as error:
        raise RuntimeOpRefused(
            RuntimeRefusalCode.OP_INVALID,
            "frame",
            f"not canonical JSON: {type(error).__name__}",
        ) from None
    return text.encode("utf-8")


def _no_constant(name: str) -> object:
    raise ValueError(f"non-finite constant {name}")


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate key")
        out[key] = value
    return out


def decode_frame(
    raw: bytes,
    *,
    limit: int = MAX_FRAME_BYTES,
    stage: str = "frame",
    invalid: RuntimeRefusalCode = RuntimeRefusalCode.OP_INVALID,
    too_large: RuntimeRefusalCode = RuntimeRefusalCode.OP_INVALID,
) -> dict[str, Any]:
    """Decode one strict JSON object frame within ``limit`` bytes."""
    if type(raw) is not bytes:
        raise RuntimeOpRefused(invalid, stage, "frame is not bytes")
    if len(raw) > limit:
        raise RuntimeOpRefused(too_large, stage, f"frame exceeds {limit} bytes")
    try:
        value = json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=_unique_object,
            parse_constant=_no_constant,
        )
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise RuntimeOpRefused(invalid, stage, "frame is not strict JSON") from None
    if type(value) is not dict:
        raise RuntimeOpRefused(invalid, stage, "frame is not a JSON object")
    return value


# --- 5.1 plan reply --------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Operation:
    op: str
    args: Mapping[str, object]

    @property
    def spec(self) -> OpSpec:
        return OPS[self.op]

    def to_json(self) -> dict[str, object]:
        return {"op": self.op, "args": dict(self.args)}


@dataclass(frozen=True, slots=True)
class PlanReply:
    """Exactly one of ``operation`` or ``result`` is set."""

    operation: Operation | None
    result: Mapping[str, object] | None


def _invalid(stage: str, cause: str) -> RuntimeOpRefused:
    return RuntimeOpRefused(RuntimeRefusalCode.OP_INVALID, stage, cause)


def _exact_keys(
    value: Mapping[str, object],
    required: set[str],
    optional: set[str],
    stage: str,
    where: str,
) -> None:
    keys = set(value)
    forbidden = sorted(keys & FORBIDDEN_FIELDS)
    if forbidden:
        raise _invalid(stage, f"{where} names forbidden field {forbidden[0]}")
    unknown = sorted(keys - required - optional)
    if unknown:
        raise _invalid(stage, f"{where} has unknown field {unknown[0]}")
    missing = sorted(required - keys)
    if missing:
        raise _invalid(stage, f"{where} is missing field {missing[0]}")


def parse_operation(
    value: object, *, pack: str | None = None, verb: str | None = None
) -> Operation:
    """Validate one operation object; with ``pack``/``verb`` also enforce the fixed mapping."""
    if type(value) is not dict:
        raise _invalid("operation", "operation is not an object")
    op = value.get("op")
    stage = op if type(op) is str and op in OPS else "operation"
    _exact_keys(value, {"op", "args"}, set(), stage, "operation")
    if type(op) is not str or op not in OPS:
        raise RuntimeOpRefused(
            RuntimeRefusalCode.OP_UNLISTED, "operation", "op is not listed"
        )
    spec = OPS[op]
    if pack is not None or verb is not None:
        mapped = OPS_BY_VERB.get((pack or "", verb or ""))
        if mapped is None or mapped.op != op:
            raise RuntimeOpRefused(
                RuntimeRefusalCode.OP_UNLISTED,
                op,
                "op is not the mapped op for the approved verb",
            )
    args = value["args"]
    if type(args) is not dict:
        raise _invalid(op, "args is not an object")
    _exact_keys(
        args,
        {a.name for a in spec.args if a.required},
        {a.name for a in spec.args if not a.required},
        op,
        "args",
    )
    parsed: dict[str, object] = {}
    for arg in spec.args:
        if arg.name not in args:
            if arg.default is not None:
                parsed[arg.name] = arg.default
            continue
        if not arg.check(args[arg.name]):
            raise _invalid(op, f"arg {arg.name} has a bad type, shape or range")
        parsed[arg.name] = args[arg.name]
    return Operation(op, parsed)


def parse_plan_reply(raw: bytes, *, pack: str, verb: str) -> PlanReply:
    """Parse a worker's plan-phase reply frame (at most 32 KiB, one operation)."""
    frame = decode_frame(raw)
    keys = set(frame)
    if "operation" in keys and "result" in keys:
        raise _invalid("plan", "reply carries both operation and result")
    body = "operation" if "operation" in keys else "result"
    _exact_keys(frame, {"version", body}, set(), "plan", "reply")
    if not _is_int(frame["version"]) or frame["version"] != CONTRACT_VERSION:
        raise _invalid("plan", "unsupported contract version")
    if body == "result":
        if type(frame["result"]) is not dict:
            raise _invalid("plan", "result is not an object")
        return PlanReply(None, frame["result"])
    return PlanReply(parse_operation(frame["operation"], pack=pack, verb=verb), None)


# --- 5.3 project-phase operation_result ------------------------------------------------------


def rollout_job_id(rollout_id: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, _ROLLOUT_NAMESPACE + rollout_id))


@dataclass(frozen=True, slots=True)
class Resource:
    kind: str
    id: str
    job_id: str | None


@dataclass(frozen=True, slots=True)
class RolloutValue:
    rollout_id: str
    job_id: str
    status: str


@dataclass(frozen=True, slots=True)
class RolloutEvent:
    sequence: int | None
    kind: str
    message: str | None


@dataclass(frozen=True, slots=True)
class RolloutEventsValue:
    rollout_id: str
    events: tuple[RolloutEvent, ...]
    next: int
    has_more: bool


@dataclass(frozen=True, slots=True)
class RolloutCheckpointsValue:
    rollout_id: str
    checkpoints: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class HarborCounts:
    total: int
    completed: int
    errored: int
    cancelled: int
    running: int
    pending: int


@dataclass(frozen=True, slots=True)
class HarborJobValue:
    job: str
    state: str
    counts: HarborCounts


@dataclass(frozen=True, slots=True)
class HarborRollout:
    trial: str
    state: str
    reward: float | None


@dataclass(frozen=True, slots=True)
class HarborRolloutsValue:
    job: str
    rollouts: tuple[HarborRollout, ...]
    counts: HarborCounts


Value = (
    RolloutValue
    | RolloutEventsValue
    | RolloutCheckpointsValue
    | HarborJobValue
    | HarborRolloutsValue
)


@dataclass(frozen=True, slots=True)
class OperationResult:
    op: str
    status: str  # "ok" | "refused"
    effect: Effect | None = None
    resource: Resource | None = None
    value: Value | None = None
    code: RuntimeRefusalCode | None = None
    stage: str | None = None


def _reply_invalid(stage: str, cause: str) -> RuntimeOpRefused:
    return RuntimeOpRefused(RuntimeRefusalCode.REPLY_INVALID, stage, cause)


def _closed(
    value: object, required: set[str], optional: set[str], stage: str, where: str
) -> dict:
    if type(value) is not dict:
        raise _reply_invalid(stage, f"{where} is not an object")
    keys = set(value)
    unknown = sorted(keys - required - optional)
    if unknown:
        raise _reply_invalid(stage, f"{where} has unknown field {unknown[0]}")
    missing = sorted(required - keys)
    if missing:
        raise _reply_invalid(stage, f"{where} is missing field {missing[0]}")
    return value


def _text(value: object, low: int, high: int, stage: str, where: str) -> str:
    if type(value) is not str or not low <= len(value) <= high:
        raise _reply_invalid(stage, f"{where} must be a {low}..{high} char string")
    return value


def _shaped(value: object, regex: re.Pattern[str], stage: str, where: str) -> str:
    if type(value) is not str or regex.fullmatch(value) is None:
        raise _reply_invalid(stage, f"{where} has a bad shape")
    return value


def _counts(value: object, stage: str) -> HarborCounts:
    body = _closed(value, set(_COUNT_KEYS), set(), stage, "counts")
    for key in _COUNT_KEYS:
        if not _is_int(body[key]) or body[key] < 0:
            raise _reply_invalid(stage, f"counts.{key} must be a non-negative int")
    if body["total"] > MAX_HARBOR_TASKS:
        raise _reply_invalid(stage, f"counts.total exceeds {MAX_HARBOR_TASKS}")
    if sum(body[key] for key in _COUNT_KEYS[1:]) > body["total"]:
        raise _reply_invalid(stage, "counts exceed counts.total")
    return HarborCounts(**{key: body[key] for key in _COUNT_KEYS})


def _rollout_value(value: object, stage: str) -> RolloutValue:
    body = _closed(value, {"rollout_id", "job_id", "status"}, set(), stage, "value")
    rollout_id = _shaped(body["rollout_id"], _ROLLOUT_ID, stage, "value.rollout_id")
    if body["job_id"] != rollout_job_id(rollout_id):
        raise _reply_invalid(stage, "value.job_id is not derived from rollout_id")
    return RolloutValue(
        rollout_id,
        body["job_id"],
        _text(body["status"], 1, MAX_STATUS_CHARS, stage, "status"),
    )


def _events_value(value: object, stage: str, after: int) -> RolloutEventsValue:
    body = _closed(
        value, {"rollout_id", "events", "next", "has_more"}, set(), stage, "value"
    )
    rollout_id = _shaped(body["rollout_id"], _ROLLOUT_ID, stage, "value.rollout_id")
    events = body["events"]
    if type(events) is not list or len(events) > MAX_EVENTS:
        raise _reply_invalid(
            stage, f"value.events must be a list of at most {MAX_EVENTS}"
        )
    parsed: list[RolloutEvent] = []
    for raw in events:
        event = _closed(raw, {"sequence", "kind"}, {"message"}, stage, "event")
        sequence = event["sequence"]
        if sequence is not None and (not _is_int(sequence) or sequence <= after):
            raise _reply_invalid(stage, "event.sequence must be null or an int > after")
        message = event.get("message")
        if message is not None or "message" in event:
            message = _text(message, 0, MAX_EVENT_MESSAGE_CHARS, stage, "event.message")
        parsed.append(
            RolloutEvent(
                sequence,
                _text(event["kind"], 0, MAX_EVENT_KIND_CHARS, stage, "kind"),
                message,
            )
        )
    if not _is_int(body["next"]) or not after <= body["next"] <= MAX_AFTER:
        raise _reply_invalid(stage, "value.next must be an int >= after")
    if type(body["has_more"]) is not bool:
        raise _reply_invalid(stage, "value.has_more must be a bool")
    return RolloutEventsValue(rollout_id, tuple(parsed), body["next"], body["has_more"])


def _checkpoints_value(value: object, stage: str, request: Operation) -> RolloutCheckpointsValue:
    body = _closed(value, {"rollout_id", "checkpoints"}, set(), stage, "value")
    rollout_id = _shaped(body["rollout_id"], _ROLLOUT_ID, stage, "value.rollout_id")
    if rollout_id != request.args["rollout_id"]:
        raise _reply_invalid(stage, "value.rollout_id is not the requested rollout")
    ids = body["checkpoints"]
    if type(ids) is not list or len(ids) > MAX_CHECKPOINTS:
        raise _reply_invalid(
            stage, f"value.checkpoints must be a list of at most {MAX_CHECKPOINTS}"
        )
    parsed = tuple(
        _shaped(item, _SERVICE_CHECKPOINT, stage, "value.checkpoints[]") for item in ids
    )
    if len(set(parsed)) != len(parsed):
        raise _reply_invalid(stage, "value.checkpoints has duplicates")
    return RolloutCheckpointsValue(rollout_id, parsed)


def _harbor_state(value: object, stage: str) -> str:
    if type(value) is not str or value not in HARBOR_STATES:
        raise _reply_invalid(stage, "state is not a Harbor job state")
    return value


def _harbor_job_value(value: object, stage: str) -> HarborJobValue:
    body = _closed(value, {"job", "state", "counts"}, set(), stage, "value")
    return HarborJobValue(
        _shaped(body["job"], _HARBOR_JOB, stage, "value.job"),
        _harbor_state(body["state"], stage),
        _counts(body["counts"], stage),
    )


def _harbor_rollouts_value(value: object, stage: str) -> HarborRolloutsValue:
    body = _closed(value, {"job", "rollouts", "counts"}, set(), stage, "value")
    rollouts = body["rollouts"]
    if type(rollouts) is not list or len(rollouts) > MAX_HARBOR_TASKS:
        raise _reply_invalid(
            stage, f"value.rollouts must be a list of at most {MAX_HARBOR_TASKS}"
        )
    parsed: list[HarborRollout] = []
    for raw in rollouts:
        rollout = _closed(raw, {"trial", "state"}, {"reward"}, stage, "rollout")
        reward = rollout.get("reward")
        if "reward" in rollout and (
            type(reward) not in (int, float) or not math.isfinite(reward)  # type: ignore[arg-type]
        ):
            raise _reply_invalid(stage, "rollout.reward must be a finite number")
        parsed.append(
            HarborRollout(
                _text(rollout["trial"], 1, MAX_TRIAL_CHARS, stage, "rollout.trial"),
                _text(rollout["state"], 1, MAX_STATUS_CHARS, stage, "rollout.state"),
                None if reward is None else float(reward),
            )
        )
    return HarborRolloutsValue(
        _shaped(body["job"], _HARBOR_JOB, stage, "value.job"),
        tuple(parsed),
        _counts(body["counts"], stage),
    )


def _resource(value: object, spec: OpSpec) -> Resource:
    stage = spec.op
    if spec.pack == "containers":
        body = _closed(value, {"kind", "id", "job_id"}, set(), stage, "resource")
        if body["kind"] != "rollout":
            raise _reply_invalid(stage, "resource.kind must be rollout")
        rollout_id = _shaped(body["id"], _ROLLOUT_ID, stage, "resource.id")
        if body["job_id"] != rollout_job_id(rollout_id):
            raise _reply_invalid(
                stage, "resource.job_id is not derived from resource.id"
            )
        return Resource("rollout", rollout_id, body["job_id"])
    body = _closed(value, {"kind", "id"}, set(), stage, "resource")
    if body["kind"] != "job":
        raise _reply_invalid(stage, "resource.kind must be job")
    return Resource("job", _shaped(body["id"], _HARBOR_JOB, stage, "resource.id"), None)


def _value(spec: OpSpec, value: object, request: Operation) -> Value:
    stage = spec.op
    if spec.op == "counter.events":
        return _events_value(value, stage, request.args["after"])  # type: ignore[arg-type]
    if spec.op == "counter.checkpoints":
        return _checkpoints_value(value, stage, request)
    if spec.pack == "containers":
        return _rollout_value(value, stage)
    if spec.op == "harbor.rollouts":
        return _harbor_rollouts_value(value, stage)
    return _harbor_job_value(value, stage)


def parse_operation_result(value: object, request: Operation) -> OperationResult:
    """Validate a project-phase ``context.operation_result`` against the request it answers."""
    spec = request.spec
    stage = spec.op
    if type(value) is not dict:
        raise _reply_invalid(stage, "operation_result is not an object")
    if value.get("op") != spec.op:
        raise _reply_invalid(stage, "operation_result.op does not match the request")
    status = value.get("status")
    if status == "refused":
        body = _closed(
            value, {"op", "status", "code", "stage"}, set(), stage, "operation_result"
        )
        try:
            code = RuntimeRefusalCode(body["code"])
        except ValueError:
            raise _reply_invalid(stage, "refusal code is not a runtime code") from None
        if body["stage"] != spec.op:
            raise _reply_invalid(stage, "refusal stage must be the op")
        return OperationResult(spec.op, "refused", code=code, stage=spec.op)
    if status != "ok":
        raise _reply_invalid(stage, "operation_result.status must be ok or refused")
    body = _closed(
        value,
        {"op", "status", "effect", "value"},
        {"resource"},
        stage,
        "operation_result",
    )
    try:
        effect = Effect(body["effect"])
    except ValueError:
        raise _reply_invalid(
            stage, "effect is not none, receipted or replayed"
        ) from None
    if spec.effectful == (effect is Effect.NONE):
        raise _reply_invalid(stage, "effect does not match the op approval class")
    resource = _resource(body["resource"], spec) if "resource" in body else None
    parsed = _value(spec, body["value"], request)
    if resource is not None:
        owned = (
            parsed.job
            if isinstance(parsed, (HarborJobValue, HarborRolloutsValue))
            else (parsed.rollout_id)
        )
        if resource.id != owned:
            raise _reply_invalid(stage, "resource.id disagrees with value")
    return OperationResult(
        spec.op, "ok", effect=effect, resource=resource, value=parsed
    )
