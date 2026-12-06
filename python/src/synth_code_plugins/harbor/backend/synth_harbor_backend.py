"""Plan and project Harbor runtime operations without accessing the service."""

from __future__ import annotations

import json
import math
import re
import sys

__all__ = ["dispatch", "main"]

_MAX_WIRE = 32 * 1024
_MAX_TASKS = 8
_DATASET = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}(?:/[A-Za-z0-9][A-Za-z0-9_.-]{0,63})?@[0-9][0-9A-Za-z_.-]{0,63}"
)
_JOB = re.compile(r"[a-f0-9]{32}")
_OPERATIONS = {
    "launch": "harbor.submit",
    "reattach": "harbor.get",
    "follow": "harbor.rollouts",
    "cancel": "harbor.cancel",
}
_MUTATIONS = frozenset({"harbor.submit", "harbor.cancel"})
_STATES = frozenset(
    {
        "queued",
        "running",
        "cancel_requested",
        "succeeded",
        "failed",
        "cancelled",
    }
)
_COUNT_FIELDS = frozenset(
    {"total", "completed", "errored", "cancelled", "running", "pending"}
)
_REFUSAL_CODES = frozenset(
    {
        "runtime_op_unlisted",
        "runtime_op_invalid",
        "runtime_identity_forged",
        "runtime_unregistered",
        "runtime_revoked",
        "runtime_resource_not_owned",
        "runtime_approval_required",
        "runtime_effect_conflict",
        "runtime_effect_in_doubt",
        "runtime_unavailable",
        "runtime_refused",
        "runtime_not_found",
        "runtime_unauthorized",
        "runtime_reply_invalid",
        "runtime_reply_too_large",
        "runtime_ledger_unavailable",
        "runtime_fork_unsupported",
        "plugin_sandbox_network_denied",
    }
)


class Refusal(ValueError):
    def __init__(self, code: str, stage: str, cause: str):
        super().__init__(code)
        self.error = {"code": code, "stage": stage, "cause": cause}


def _job_id(value: object) -> bool:
    return isinstance(value, str) and _JOB.fullmatch(value) is not None


def _arguments(op: str, args: object) -> dict:
    invalid = Refusal("runtime_op_invalid", op, "invalid_arguments")
    if not isinstance(args, dict):
        raise invalid
    if op == "harbor.submit":
        if args.keys() != {"dataset", "agent", "tasks"}:
            raise invalid
        dataset, agent, tasks = args["dataset"], args["agent"], args["tasks"]
        if (
            not isinstance(dataset, str)
            or not _DATASET.fullmatch(dataset)
            or agent not in ("nop", "oracle")
            or type(tasks) is not int
            or not 1 <= tasks <= _MAX_TASKS
        ):
            raise invalid
    elif args.keys() != {"job"} or not _job_id(args["job"]):
        raise invalid
    return args


def _valid_counts(value: object) -> bool:
    return (
        isinstance(value, dict)
        and value.keys() == _COUNT_FIELDS
        and all(
            type(count) is int and 0 <= count <= _MAX_TASKS for count in value.values()
        )
        and sum(value[key] for key in _COUNT_FIELDS - {"total"}) <= value["total"]
    )


def _valid_rollout(row: object) -> bool:
    if (
        not isinstance(row, dict)
        or row.keys() not in ({"trial", "state"}, {"trial", "state", "reward"})
        or not isinstance(row["trial"], str)
        or not 0 < len(row["trial"]) <= 256
        or not isinstance(row["state"], str)
        or not 0 < len(row["state"]) <= 64
    ):
        return False
    if "reward" not in row:
        return True
    reward = row["reward"]
    try:
        return type(reward) in (int, float) and math.isfinite(reward)
    except OverflowError:
        return False


def _project(op: str, args: dict, reply: object) -> dict:
    invalid = Refusal("runtime_reply_invalid", op, "invalid_operation_result")
    if not isinstance(reply, dict) or reply.get("op") != op:
        raise invalid
    if reply.get("status") == "refused":
        code = reply.get("code")
        if (
            reply.keys() != {"op", "status", "code", "stage"}
            or not isinstance(code, str)
            or code not in _REFUSAL_CODES
            or reply["stage"] != op
        ):
            raise invalid
        raise Refusal(code, op, "runtime_refused")
    required = {"op", "status", "effect", "value"}
    if (
        reply.keys() not in (required, required | {"resource"})
        or reply["status"] != "ok"
    ):
        raise invalid
    effects = ("receipted", "replayed") if op in _MUTATIONS else ("none",)
    value = reply["value"]
    if (
        reply["effect"] not in effects
        or not isinstance(value, dict)
        or not _job_id(value.get("job"))
        or (op != "harbor.submit" and args["job"] != value["job"])
        or not _valid_counts(value.get("counts"))
    ):
        raise invalid
    if "resource" in reply and reply["resource"] != {"kind": "job", "id": value["job"]}:
        raise invalid
    if op == "harbor.rollouts":
        if value.keys() != {"job", "rollouts", "counts"}:
            raise invalid
        rows = value["rollouts"]
        if (
            not isinstance(rows, list)
            or len(rows) > _MAX_TASKS
            or not all(_valid_rollout(row) for row in rows)
        ):
            raise invalid
    elif (
        value.keys() != {"job", "state", "counts"}
        or not isinstance(value["state"], str)
        or value["state"] not in _STATES
    ):
        raise invalid
    return value


def dispatch(request: object) -> dict:
    invalid = Refusal("backend_request_invalid", "decode", "invalid_backend_envelope")
    if (
        not isinstance(request, dict)
        or request.keys() != {"version", "pack", "verb", "arguments", "context"}
        or type(request["version"]) is not int
        or request["version"] != 1
        or request["pack"] != "harbor"
    ):
        raise invalid
    verb, context = request["verb"], request["context"]
    if not isinstance(verb, str) or not isinstance(context, dict):
        raise invalid
    op = _OPERATIONS.get(verb)
    if op is None:
        raise Refusal("runtime_op_unlisted", "admission", "unknown_verb")
    args = _arguments(op, request["arguments"])
    phase = context.get("phase")
    fields = {"phase", "state_dir", "effect_id"}
    if phase == "plan" and context.keys() <= fields:
        return {"operation": {"op": op, "args": args}}
    if phase == "project" and context.keys() <= (fields | {"operation_result"}):
        return {"result": _project(op, args, context.get("operation_result"))}
    raise invalid


def _strict_object(pairs):
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("duplicate JSON field")
    return value


def _non_json_constant(_):
    raise ValueError("non-JSON constant")


def main() -> None:
    try:
        raw = sys.stdin.buffer.read(_MAX_WIRE + 1)
        if len(raw) > _MAX_WIRE:
            raise Refusal("backend_request_invalid", "decode", "request_too_large")
        try:
            request = json.loads(
                raw, object_pairs_hook=_strict_object, parse_constant=_non_json_constant
            )
        except (ValueError, RecursionError) as error:
            raise Refusal(
                "backend_request_invalid", "decode", "invalid_json"
            ) from error
        result = {"version": 1, **dispatch(request)}
    except Refusal as refusal:
        result = {"version": 1, "error": refusal.error}
    json.dump(
        result, sys.stdout, allow_nan=False, sort_keys=True, separators=(",", ":")
    )
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
