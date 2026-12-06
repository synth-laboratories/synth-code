"""Plan and project host-brokered Containers contract-v2 rollout operations."""

from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from uuid import NAMESPACE_URL, uuid5

MIN_VERSION = "0.5.0"
FRAME_BYTES = 32 * 1024
MAX_CURSOR = 2**53 - 1
MAX_CHECKPOINTS = 32
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,95}")
DERIVED_ROLLOUT = re.compile(r"sc-[0-9a-f]{40}")
SERVICE_CHECKPOINT = re.compile(r"ckpt_[0-9a-f]{1,64}")
TASK_INSTANCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,191}")
EFFECT_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,255}")
OPERATIONS = {
    "start": ("counter.start", {"task_instance_id"}, {"seed"}),
    "attach": ("counter.get", {"rollout_id"}, set()),
    "logs": ("counter.events", {"rollout_id"}, {"after"}),
    "checkpoints": ("counter.checkpoints", {"rollout_id"}, set()),
    "stop": ("counter.terminate", {"rollout_id"}, set()),
    "fork": ("counter.fork", {"rollout_id", "checkpoint_id"}, set()),
}
MUTATIONS = frozenset({"start", "stop", "fork"})
REFUSALS = frozenset({
    "runtime_op_unlisted", "runtime_op_invalid", "runtime_identity_forged",
    "runtime_unregistered", "runtime_revoked", "runtime_resource_not_owned",
    "runtime_approval_required", "runtime_effect_conflict", "runtime_effect_in_doubt",
    "runtime_fork_unsupported", "runtime_unavailable", "runtime_refused", "runtime_not_found",
    "runtime_unauthorized", "runtime_reply_invalid", "runtime_reply_too_large",
    "runtime_ledger_unavailable", "plugin_sandbox_network_denied",
})


@dataclass(frozen=True)
class Refusal(Exception):
    code: str
    stage: str
    cause: str


def matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def encode(value):
    return json.dumps(value, allow_nan=False, sort_keys=True, separators=(",", ":"))


def validate(request):
    if (
        not isinstance(request, dict)
        or request.keys() != {"version", "pack", "verb", "arguments", "context"}
        or type(request["version"]) is not int
        or request["version"] != 1
        or request["pack"] != "containers"
    ):
        raise Refusal("runtime_op_invalid", "request", "containers_backend_v1_required")
    verb, arguments, context = request["verb"], request["arguments"], request["context"]
    if not isinstance(verb, str) or verb not in OPERATIONS:
        raise Refusal("runtime_op_unlisted", "request", "unsupported_containers_verb")
    op, required, optional = OPERATIONS[verb]
    if not isinstance(arguments, dict) or not required <= arguments.keys() <= required | optional:
        raise Refusal("runtime_op_invalid", op, "declared_arguments_required")
    for name, value in arguments.items():
        if name == "seed":
            valid = type(value) is int and -(2**31) <= value <= 2**31 - 1
        elif name == "after":
            valid = type(value) is int and 0 <= value <= MAX_CURSOR
        elif name == "task_instance_id":
            valid = matches(TASK_INSTANCE, value)
        else:
            valid = matches(DERIVED_ROLLOUT if name == "rollout_id" else IDENTIFIER, value)
        if not valid:
            raise Refusal("runtime_op_invalid", op, f"invalid_{name}")
    required_context = {"state_dir", "phase"}
    if isinstance(context, dict) and context.get("phase") == "project":
        required_context.add("operation_result")
    if (
        not isinstance(context, dict)
        or not required_context <= context.keys() <= required_context | {"effect_id"}
        or context["phase"] not in ("plan", "project")
        or not isinstance(context["state_dir"], str)
        or not Path(context["state_dir"]).is_absolute()
    ):
        raise Refusal("runtime_op_invalid", op, "broker_context_required")
    effect = context.get("effect_id")
    if verb in MUTATIONS and not matches(EFFECT_ID, effect):
        raise Refusal("runtime_approval_required", op, "committed_effect_id_required")
    if effect is not None and not matches(EFFECT_ID, effect):
        raise Refusal("runtime_op_invalid", op, "invalid_effect_id")
    return verb, op, arguments, context


def installed_version():
    from packaging.version import Version

    requirement = f"install synth-containers=={MIN_VERSION}"
    try:
        installed = version("synth-containers")
    except PackageNotFoundError:
        raise Refusal("containers_missing", "install", requirement) from None
    if Version(installed) < Version(MIN_VERSION):
        raise Refusal("containers_too_old", "install", requirement)
    return installed


def project_events(value, after, invalid):
    if value.keys() != {"rollout_id", "events", "next", "has_more"}:
        raise invalid
    events, cursor, more = value["events"], value["next"], value["has_more"]
    if (
        not isinstance(events, list) or len(events) > 32
        or type(cursor) is not int or not after <= cursor <= MAX_CURSOR
        or type(more) is not bool
    ):
        raise invalid
    for event in events:
        if (
            not isinstance(event, dict)
            or not {"sequence", "kind"} <= event.keys() <= {"sequence", "kind", "message"}
            or not isinstance(event["kind"], str) or len(event["kind"]) > 128
        ):
            raise invalid
        if "message" in event and (
            not isinstance(event["message"], str) or len(event["message"]) > 512
        ):
            raise invalid
        sequence = event["sequence"]
        if sequence is not None and (type(sequence) is not int or sequence <= after):
            raise invalid
    return value


def project(verb, op, arguments, result):
    invalid = Refusal("runtime_reply_invalid", op, "invalid_operation_result")
    if not isinstance(result, dict):
        raise invalid
    if result.get("op") != op:
        raise invalid
    if result.get("status") == "refused":
        code = result.get("code")
        if (
            result.keys() != {"op", "status", "code", "stage"}
            or not isinstance(code, str) or code not in REFUSALS or result["stage"] != op
        ):
            raise invalid
        raise Refusal(code, op, "host_operation_refused")
    allowed_effects = ("receipted", "replayed") if verb in MUTATIONS else ("none",)
    required = {"op", "status", "effect", "value"}
    if (
        not required <= result.keys() <= required | {"resource"}
        or result["status"] != "ok" or result["effect"] not in allowed_effects
    ):
        raise invalid
    value = result["value"]
    if not isinstance(value, dict) or not matches(DERIVED_ROLLOUT, value.get("rollout_id")):
        raise invalid
    rollout = value["rollout_id"]
    job = str(uuid5(NAMESPACE_URL, "synth-containers/rollout/" + rollout))
    if "resource" in result and result["resource"] != {"kind": "rollout", "id": rollout, "job_id": job}:
        raise invalid
    if verb == "fork" and rollout == arguments["rollout_id"]:
        raise invalid
    if verb not in ("start", "fork") and rollout != arguments["rollout_id"]:
        raise invalid
    if verb == "logs":
        return project_events(value, arguments.get("after", 0), invalid)
    if verb == "checkpoints":
        checkpoints = value.get("checkpoints")
        if (
            value.keys() != {"rollout_id", "checkpoints"}
            or not isinstance(checkpoints, list)
            or len(checkpoints) > MAX_CHECKPOINTS
            or any(not matches(SERVICE_CHECKPOINT, item) for item in checkpoints)
            or len(set(checkpoints)) != len(checkpoints)
        ):
            raise invalid
        return value
    if (
        value.keys() != {"rollout_id", "job_id", "status"} or value["job_id"] != job
        or not isinstance(value["status"], str) or not 1 <= len(value["status"]) <= 64
    ):
        raise invalid
    return value


def dispatch(request):
    verb, op, arguments, context = validate(request)
    installed_version()
    if context["phase"] == "plan":
        return {"operation": {"op": op, "args": arguments}}
    return {"result": project(verb, op, arguments, context["operation_result"])}


def reject_constant(value):
    raise ValueError(f"invalid JSON constant {value}")


def unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON field")
    return obj


def respond(raw):
    try:
        if len(raw) > FRAME_BYTES:
            raise Refusal("runtime_op_invalid", "request", "request_budget_exceeded")
        try:
            request = json.loads(
                raw.decode("utf-8"), parse_constant=reject_constant, object_pairs_hook=unique_object,
            )
        except (ValueError, RecursionError):
            raise Refusal("runtime_op_invalid", "request", "json_object_required") from None
        result = encode({"version": 1, **dispatch(request)})
        if len(result.encode("utf-8")) > FRAME_BYTES:
            raise Refusal("runtime_reply_too_large", "project", "response_budget_exceeded")
        return result
    except Refusal as error:
        return encode({
            "version": 1, "error": {"code": error.code, "stage": error.stage, "cause": error.cause},
        })


if __name__ == "__main__":
    print(respond(sys.stdin.buffer.read(FRAME_BYTES + 1)))
