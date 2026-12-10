"""Owner-approved matched comparisons using the installed local job supervisor."""

from __future__ import annotations

import hashlib
import json
import math
import re
import secrets
import sys
from pathlib import Path
from statistics import fmean
from tempfile import TemporaryDirectory

from synth_code_plugins._sdk.backend_process import BackendRefused

from .bounded_comparison_runner import dispatch_run_bounded_comparison
from .brief_store import BriefStore
from .client import Client, Rejected
from .limits import LIMITS
from .plugin_commands import _scope
from .research_jobs import TIMEOUT_SECONDS_MAX, Job, Runner, encode, lock
from .workspace_evaluator import _read, run_evaluator

_REQUEST_MAX = LIMITS.workspace_comparison_request_bytes_max
_TARGET = "bounded-comparison.json"
_OWNER_FIELDS = frozenset({
    "decision", "expected_preview_digest", "current_selection_revision", "actor_id",
    "grant_remaining_micros", "grant_max_wall_seconds", "discovery_measurement",
    "confirmation_measurement",
})


def _digest(value: object) -> str:
    return hashlib.sha256(encode(value)).hexdigest()


def _preview(payload: dict, store: BriefStore) -> dict:
    if (
        not isinstance(payload, dict)
        or _OWNER_FIELDS.intersection(payload)
        or payload.get("max_cost_usd_micros") != 0
        or payload.get("estimated_cost_usd_micros") != 0
        or type(payload.get("max_wall_seconds")) is not int
        or not 1 <= payload["max_wall_seconds"] <= TIMEOUT_SECONDS_MAX
        or "max_cost_usd" in payload
        or "estimated_cost_usd" in payload
        or not isinstance(payload.get("checkpoint"), dict)
        or payload["checkpoint"].get("execution_mode") != "matched_seed_rerun"
        or payload.get("restore_semantics") != "none"
        or not isinstance(payload.get("confirmation_split"), dict)
    ):
        raise ValueError("Expected a zero-cost matched seed rerun with a designated holdout.")
    preview = dispatch_run_bounded_comparison(payload, brief_store=store)
    if not preview["ok"]:
        raise ValueError(f'{preview["code"]}: {preview["detail"]}')
    return preview


def _effect(operation: str) -> str:
    return "pack-call-" + _digest(["workspace-compare", operation])[:32]


def _job(client: Client, workspace: Path, effect: str) -> Job:
    return Job(client.state, client.run, workspace, effect)


def _request(job: Job, args: dict) -> dict:
    retained = job.read("comparison-request")
    if retained is None or args != _arguments(retained):
        raise ValueError("The retained comparison request differs from the approved scope.")
    return retained["request"]


def _arguments(retained: dict) -> dict:
    request = retained["request"]
    return {
        "request_sha256": _digest(retained),
        "operation": request["operation_id"],
        "selection_revision": request["anchor"]["revision"],
        "task_sha256": request["recipe_sha256"],
        "baseline_sha256": request["baseline_policy_sha256"],
        "candidate_sha256": request["candidate_policy_sha256"],
        "evaluator_sha256": request["evaluator_sha256"],
        "development_pairs": len(request["discovery_split"]["seed_ids"]),
        "heldout_pairs": len(request["confirmation_split"]["seed_ids"]),
        "max_trials": request["max_trials"],
        "max_wall_seconds": request["max_wall_seconds"],
        "max_cost_usd_micros": 0,
    }


def run(
    client: Client, selection: dict, path: Path, approve_digest: str | None, deny_digest: str | None,
    *, prepare_for_core: bool = False,
) -> dict:
    payload = json.loads(_read(path, _REQUEST_MAX))
    if not isinstance(payload, dict):
        raise ValueError("The comparison request must be a JSON object.")
    anchor = {
        "selection_id": selection["revision"],
        "run_id": client.run,
        "trial_id": selection["selected"][1]["episode"],
        "revision": selection["revision"],
    }
    if payload.get("anchor", anchor) != anchor:
        raise ValueError("The request anchor differs from the captured selection.")
    payload["anchor"] = anchor
    workspace = Path(client.send("describe")["target"])
    if path.resolve().is_relative_to(workspace.resolve()):
        raise ValueError("Keep the private comparison request outside the evaluated workspace.")
    if Path(payload["worktree"]["isolated_path"]).resolve() != workspace.resolve():
        raise ValueError("The request must name the daemon's bound evaluation workspace.")
    with TemporaryDirectory(dir=client.state) as scratch:
        _preview(payload, BriefStore(Path(scratch)))
    operation = payload["operation_id"]
    if prepare_for_core and not re.fullmatch(r"[A-Za-z0-9_-]{1,96}", operation):
        raise ValueError("A Core comparison requires a short operation identifier.")
    effect = _effect(operation)
    job = _job(client, workspace, effect)
    job.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with lock(job.directory / "comparison.lock"):
        retained = job.read("comparison-request")
        if retained is None:
            retained = {"request": payload, "salt": secrets.token_hex(32)}
            if prepare_for_core:
                retained["origin"] = "core"
            job.write("comparison-request", retained)
        elif _digest(retained["request"]) != _digest(payload):
            raise ValueError("The retained operation has a different comparison request.")
        if (retained.get("origin") == "core") != prepare_for_core:
            raise ValueError("The operation was retained for a different submission route.")
    arguments = _arguments(retained)
    scope = _scope(client, workspace, "workspace")
    if prepare_for_core:
        authorization = {
            "schema": "synth.workspace-comparison.prepared.v1",
            "scope": scope,
            "arguments": arguments,
        }
        client.send(
            "record", id=f"compare-ready-{effect}", kind="core.decision",
            cause=selection["event"], summary=encode(authorization).decode(),
        )
        return {"handle": effect, "phase": "prepared", "scope": arguments}
    intent = {
        "pack": "workspace", "verb": "compare", "approval": "native_approval",
        "scope": scope, "arguments": arguments,
    }
    # A salted commitment in the journal prevents guessing small holdout rosters.
    proposed = client.send(
        "propose", cause=selection["event"], action="workspace_compare", before=None,
        effect=effect, name=_TARGET, content=encode(intent).decode(),
    )
    preview = client.send("preview", effect=effect)
    decision_digest = approve_digest if deny_digest is None else deny_digest
    if decision_digest is not None:
        if decision_digest != proposed["digest"]:
            raise ValueError("The approval digest differs from the native preview.")
        if preview["phase"] == "proposed":
            client.send("approve" if deny_digest is None else "deny", effect=effect, digest=decision_digest)
            preview = client.send("preview", effect=effect)
        if approve_digest is not None and preview["phase"] in {"approved", "claimed", "dispatching", "in_doubt"}:
            # Execute owns recovery of the original operation. Readback never drives this transition.
            client.send("execute", effect=effect)
            preview = client.send("preview", effect=effect)
    return _status(job, effect, preview, arguments)


def inspect(client: Client, operation: str) -> dict:
    effect = _effect(operation)
    preview = client.send("preview", effect=effect)
    intent = json.loads(preview["content"])
    workspace = Path(client.send("describe")["target"])
    arguments = intent["arguments"]
    if (
        (intent["pack"], intent["verb"]) != ("workspace", "compare")
        or intent["scope"] != _scope(client, workspace, "workspace")
        or arguments["operation"] != operation
    ):
        raise ValueError("No comparison matches the retained operation and workspace.")
    return _status(_job(client, workspace, effect), effect, preview, arguments)


_RESULT_VIEW = "bounded-comparison"
_RESULT_DIALECT = "matched-workspace-result"


def _publish_result(client: Client, source: str, digest: str, report: dict) -> dict:
    keys = (
        "classification", "execution_mode", "metric", "discovery_unit", "confirmation_unit",
        "discovery_delta", "confirmation_delta", "discovery_pairs", "confirmation_pairs",
        "preserve_negative_result", "decision",
    )
    aggregate = {key: report[key] for key in keys}
    fact = {
        "Result": aggregate["classification"].replace("_", " "),
        "Execution": aggregate["execution_mode"].replace("_", " "),
        "Metric": aggregate["metric"],
        "Discovery": f"{aggregate['discovery_delta']:+g} {aggregate['discovery_unit']}",
        "Discovery pairs": "/".join(map(str, aggregate["discovery_pairs"])),
        "Holdout": f"{aggregate['confirmation_delta']:+g} {aggregate['confirmation_unit']}",
        "Holdout pairs": "/".join(map(str, aggregate["confirmation_pairs"])),
    }
    try:
        snapshot = client.send("source.snapshot", source=source)
    except Rejected as error:
        if (error.refusal or {}).get("code") != "unknown_source":
            raise
        registration = client.send(
            "source.register", source=source, plugin="rex", dialect=_RESULT_DIALECT,
            dialect_version=1, schema_ref=f"{_RESULT_DIALECT}.v1",
            transport="push", bounds={"max_payload_bytes": 4096},
            streams={}, views=[_RESULT_VIEW], facts={"state": {"type": "object"}},
        )
        client.send(
            "source.fact", source=source, dialect=_RESULT_DIALECT, dialect_version=1,
            id=f"comparison-{digest}", kind="state", payload=fact, cause=registration["seq"],
        )
    else:
        registration = snapshot["registration"]
        latest = snapshot.get("facts", {}).get("state", {}).get("fact", {})
        if registration["dialect"] != _RESULT_DIALECT or latest.get("payload") != fact:
            raise ValueError("The comparison display source differs from its settled result.")
    return aggregate


def present(client: Client, operation: str) -> dict:
    """Open an existing settled comparison without launching any evaluation."""
    result = inspect(client, operation)
    comparison = result.get("comparison")
    if comparison is None:
        raise ValueError("The comparison has no settled result to open.")
    source = result["effect"]
    view = _RESULT_VIEW
    report = _publish_result(client, source, result["digest"], comparison["view_payload"])
    layout = client.send("ui_manage", action="observe", args={})
    if not any(item["id"] == source for item in layout["layout"]["mounts"]):
        client.send(
            "ui_manage", action="apply",
            args={
                "expected_revision": layout["revision"],
                "changes": [{"change": "mount", "mount": {
                    "id": source, "source_id": source, "view_id": view,
                    "slot": "right.top", "density": "full",
                }}],
            },
        )
    return {"source": source, "view": view, "comparison": report}


def _status(job: Job, effect: str, preview: dict, arguments: dict) -> dict:
    result = {"effect": effect, "digest": preview["digest"], "phase": preview["phase"], "scope": arguments}
    if job.read_request(required=False) is not None:
        result["job"] = job.status()
        if result["job"]["state"] == "succeeded":
            report = job.read("comparison-result")
            if report is None or report["request_sha256"] != arguments["request_sha256"]:
                raise ValueError("The completed comparison lacks a matching result.")
            result["comparison"] = report["comparison"]
            display = job.read("comparison-display")
            if display is not None:
                result["display"] = display
    return result


def launch(client: Client, workspace: Path, effect: str, operation: str, args: dict) -> dict:
    job = _job(client, workspace, effect)
    try:
        request = _request(job, args)
        with TemporaryDirectory(dir=job.directory) as scratch:
            _preview(request, BriefStore(Path(scratch)))
        status = job.launch(
            Runner.LOCAL,
            (sys.executable, "-I", "-m", "synth_code.native_workspace_comparison",
             str(client.state), client.run, effect, operation),
            timeout_seconds=args["max_wall_seconds"],
        )
    except (OSError, TypeError, ValueError, KeyError) as error:
        raise BackendRefused("workspace_evaluator_refused", "compare", str(error)) from error
    return {"effect": effect, "job": status["job"], "operation": effect}


def _scores(result: dict, roster: tuple[int, ...]) -> list[float]:
    scores = {}
    for row in result["result"]["scores"]:
        seed, reward = row["seed"], row["reward"]
        if (
            type(seed) is not int or seed in scores or type(reward) not in (int, float)
            or not math.isfinite(reward)
        ):
            raise ValueError("Evaluator returned an invalid or duplicate score.")
        scores[seed] = reward
    if set(scores) != set(roster):
        raise ValueError("Evaluator scores differ from the approved seed roster.")
    return [scores[seed] for seed in roster]


def _measure(workspace: Path, job: Job, request: dict, split: dict, role: str) -> dict:
    roster = tuple(sorted(split["seed_ids"]))
    outputs = []
    for arm in ("baseline", "candidate"):
        arguments = {
            "evaluator_sha256": request["evaluator_sha256"],
            "task_sha256": request["recipe_sha256"],
            "policy_sha256": request[f"{arm}_policy_sha256"],
        }
        root = job.directory / f"{role}-{arm}"
        root.mkdir(mode=0o700)
        outputs.append(_scores(run_evaluator(
            workspace, arguments, root, comparison_split=(role, roster), baseline=arm == "baseline",
        ), roster))
    baseline, candidate = outputs
    deltas = [after - before for before, after in zip(baseline, candidate, strict=True)]
    return {
        "split_role": split["role"], "split_id": split["split_id"],
        "evaluator_id": request["evaluator_id"], "evaluator_sha256": request["evaluator_sha256"],
        "metric": request["metric"], "unit": request["unit"],
        "baseline_mean": fmean(baseline), "candidate_mean": fmean(candidate), "delta": fmean(deltas),
        "paired_count": len(roster), "total_count": len(roster), "replicate_deltas": deltas,
        "execution_mode_observed": "matched_seed_rerun",
    }


def worker(state: Path, run_id: str, effect: str, operation: str) -> None:
    from .research_actions import verify_dispatch

    with Client(state, run_id) as client:
        preview = client.send("preview", effect=effect)
        phase = preview["phase"]
        intent, approved_operation = verify_dispatch(client, effect, None if phase == "succeeded" else operation)
        workspace = Path(client.send("describe")["target"])
        if approved_operation != operation or intent["scope"] != _scope(client, workspace, "workspace"):
            raise ValueError("The worker must use the original native dispatch and workspace.")
        job = _job(client, workspace, effect)
        request = _request(job, intent["arguments"])
    store = BriefStore(job.directory / "briefs")
    _preview(request, store)
    def dispatch(_descriptor):
        return {
            "discovery": _measure(workspace, job, request, request["discovery_split"], "train"),
            "confirmation": _measure(workspace, job, request, request["confirmation_split"], "heldout"),
        }

    comparison = dispatch_run_bounded_comparison(
        {**request, "decision": "approve", "actor_id": "owner"}, brief_store=store,
        dispatch_fn=dispatch,
    )
    if not comparison["ok"] or comparison["status"] != "dispatched":
        raise ValueError("The approved comparison produced unusable measurements.")
    report = {"request_sha256": intent["arguments"]["request_sha256"], "comparison": comparison}
    job.write("comparison-result", report)
    if "authorization_event" in intent:
        # A missing display source must never turn a completed measurement into a failed job.
        try:
            with Client(state, run_id) as client:
                _publish_result(client, effect, preview["digest"], comparison["view_payload"])
        except (OSError, ValueError):
            job.write("comparison-display", {"status": "unavailable"})




if __name__ == "__main__":
    state_arg, run_arg, effect_arg, operation_arg = sys.argv[1:]
    worker(Path(state_arg), run_arg, effect_arg, operation_arg)
