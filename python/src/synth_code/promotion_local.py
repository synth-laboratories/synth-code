"""Publish developer-visible local Craftax candidate completions for saved reviews."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from .limits import LIMITS
from .promotion_review import (
    PROMOTION_EVENT_KIND,
    PROMOTION_WORKFLOW_SLUG,
    Measurement,
    OwnerDecisionKind,
    PromotionReviewExecutor,
    RunnerCapabilities,
    SeedEvaluation,
)
from .research_events import research_event
from .workflow_runtime import CommittedEvent, WorkflowLedger, WorkspacePolicy
from .workspace_evaluator import _read

__all__ = ["record_local_review_decision", "run_local_promotion"]

SCHEMA = "synth.hillclimb.local-candidate-completion.v1"
SOURCE = "local-craftax-development"
RUNNER = "craftax-scenario-actions.v1"
IRON = "collect_iron"
CAP = LIMITS.hillclimb_glyph_heldout_pairs_max
SHA256 = re.compile(r"[a-f0-9]{64}")


def _encoded(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()


def _digest(contents: bytes) -> str:
    return hashlib.sha256(contents).hexdigest()


def _publish(path: Path, data: bytes) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent) as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
        try:
            os.link(stream.name, path)
        except FileExistsError:
            if _read(path, len(data)) != data:
                raise ValueError(
                    f"local_promotion_receipt_conflict:{path.name}"
                ) from None


def _validate_actions(raw: object, vocabulary: set[str], maximum: int) -> list[str]:
    if (
        not isinstance(raw, list)
        or not 0 < len(raw) <= maximum
        or any(
            not isinstance(action, str) or action not in vocabulary for action in raw
        )
    ):
        raise ValueError("local_promotion_invalid_action_roster")
    return raw


def _candidate_actions(data: bytes, vocabulary: set[str], maximum: int) -> list[str]:
    # This producer owns its evaluator. Candidate Python remains data and
    # cannot monkeypatch reward/achievement collection or the scenario runner.
    statements = ast.parse(data, filename="policy.py").body
    if (
        statements
        and isinstance(statements[0], ast.Expr)
        and isinstance(statements[0].value, ast.Constant)
        and isinstance(statements[0].value.value, str)
    ):
        statements = statements[1:]
    if (
        len(statements) != 1
        or not isinstance(statements[0], ast.Assign)
        or len(statements[0].targets) != 1
        or not isinstance(statements[0].targets[0], ast.Name)
        or statements[0].targets[0].id != "ACTIONS"
    ):
        raise ValueError("local_promotion_requires_literal_actions_policy")
    return _validate_actions(ast.literal_eval(statements[0].value), vocabulary, maximum)


def _dev_task(task_bytes: bytes) -> tuple[dict, list[int], list[str], set[str], int]:
    task = json.loads(task_bytes)
    fixture = task["fixture"]
    train = task["seeds"]["train"]
    if (
        not isinstance(train, list)
        or not 1 <= len(train) <= CAP
        or any(type(seed) is not int or not 0 <= seed < 2**63 for seed in train)
        or len(set(train)) != len(train)
    ):
        raise ValueError("local_promotion_invalid_development_seed_roster")
    sealed = task["seeds"].get("heldout", ())
    if set(train).intersection(sealed):
        raise ValueError("local_promotion_development_sealed_seed_overlap")
    maximum = task["max_actions"]
    vocabulary = task["vocabulary"]
    if (
        not isinstance(fixture, dict)
        or not isinstance(fixture.get("world"), dict)
        or type(maximum) is not int
        or not 1 <= maximum <= LIMITS.promotion_local_actions_max
        or not isinstance(vocabulary, list)
        or not vocabulary
        or any(not isinstance(action, str) or not action for action in vocabulary)
    ):
        raise ValueError("local_promotion_invalid_evaluator_task")
    vocab = set(vocabulary)
    incumbent = _validate_actions(task["incumbent"], vocab, maximum)
    return fixture, sorted(train), incumbent, vocab, maximum


def _scenario(engine: Path, request: dict) -> dict:
    if sys.platform != "linux":
        raise ValueError("local_promotion_evaluator_requires_linux_bubblewrap")
    command = [
        "/usr/bin/bwrap",
        "--unshare-all",
        "--die-with-parent",
        "--cap-drop",
        "ALL",
        "--clearenv",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
        "--ro-bind",
        str(engine),
        "/scenario",
    ]
    for path in ("/usr", "/bin", "/lib", "/lib64"):
        if Path(path).exists():
            command.extend(("--ro-bind", path, path))
    with tempfile.TemporaryFile(dir=engine.parent) as output:
        subprocess.run(
            [*command, "--", "/scenario"],
            input=_encoded(request),
            stdout=output,
            stderr=subprocess.PIPE,
            timeout=LIMITS.promotion_local_scenario_timeout_seconds,
            check=True,
            env={"LC_ALL": "C"},
        )
        output.seek(0)
        data = output.read(LIMITS.promotion_local_trace_bytes_max + 1)
    if len(data) > LIMITS.promotion_local_trace_bytes_max:
        raise ValueError("local_promotion_engine_trace_exceeds_bound")
    return json.loads(data)


def _observe(
    root: Path,
    engine: Path,
    fixture: dict,
    seed: int,
    actions: list[str],
    *,
    run: str,
    evaluator: str,
    policy: str,
    policy_sha256: str,
) -> SeedEvaluation:
    request = {
        **fixture,
        "seed": seed,
        "world": {**fixture["world"], "seed": seed},
        "actions": actions,
    }
    response = _scenario(engine, request)
    private = response["state"]["private"]
    achievements = private.get("achievements")
    steps = private.get("step_index")
    if (
        private.get("seed") != seed
        or private.get("invalid_action_count") != 0
        or not isinstance(achievements, list)
        or any(not isinstance(name, str) for name in achievements)
        or type(steps) is not int
        or not 0 < steps <= len(actions)
        or (
            steps != len(actions)
            and private.get("terminated") is not True
            and private.get("truncated") is not True
        )
    ):
        raise ValueError(f"local_promotion_episode_incomplete:{policy}:seed-{seed}")
    reward = Measurement.measured(private["total_reward"])
    trace = _encoded({"request": request, "response": response})
    trace_hash = _digest(trace)
    _publish(root / "traces" / f"{trace_hash}.json", trace)
    return SeedEvaluation(
        seed_id=str(seed),
        evaluator_revision=evaluator,
        hillclimb_run_id=run,
        policy_id=policy,
        policy_sha256=policy_sha256,
        reward=reward,
        achievements={"iron": IRON in achievements},
        trace_ref=f"sha256:{trace_hash}",
    )


def _require_workspace(client: Any, workspace: Path) -> None:
    if Path(client.send("describe")["target"]).resolve() != workspace.resolve():
        raise ValueError("local_promotion_attachment_workspace_mismatch")


def _native_fact(
    client: Any, identity: str, kind: str, cause: int, data: dict
) -> tuple[int, dict]:
    summary = _encoded(data).decode()
    seq = client.send("record", id=identity, kind=kind, cause=cause, summary=summary)[
        "seq"
    ]
    fact = client.event(seq)
    public = research_event(fact)
    if (
        public["kind"] != kind
        or public["run"] != client.run
        or public["payload"]["summary"] != summary
    ):
        raise ValueError("local_promotion_native_fact_mismatch")
    return seq, fact


def run_local_promotion(
    client: Any,
    workspace: Path,
    ledger: WorkflowLedger,
    policy: WorkspacePolicy,
    *,
    task: Path,
    candidate: Path,
    scenario: Path,
    scenario_sha256: str,
    cause: int,
) -> dict:
    """Evaluate one complete local development pair set, then admit its committed fact."""
    _require_workspace(client, workspace)
    definition = ledger.get_revision(ledger.active_revision())
    if (
        definition.workflow_id != PROMOTION_WORKFLOW_SLUG
        or definition.origin.get("workspace_id") != policy.workspace_id
    ):
        raise ValueError("local_promotion_requires_saved_workspace_review")
    if not SHA256.fullmatch(scenario_sha256):
        raise ValueError("local_promotion_scenario_pin_required")
    if not task.resolve().is_relative_to(
        workspace.resolve()
    ) or not candidate.resolve().is_relative_to(workspace.resolve()):
        raise ValueError("local_promotion_inputs_outside_workspace")
    maximum = LIMITS.workspace_evaluator_input_bytes_max
    fixture, seeds, baseline, vocabulary, action_limit = _dev_task(_read(task, maximum))
    candidate_bytes = _read(candidate, maximum)
    actions = _candidate_actions(candidate_bytes, vocabulary, action_limit)
    scenario_bytes = _read(scenario, LIMITS.workspace_evaluator_grader_bytes_max)
    if _digest(scenario_bytes) != scenario_sha256:
        raise ValueError("local_promotion_scenario_pin_mismatch")
    evaluator = _digest(
        _encoded(
            {
                "protocol": RUNNER,
                "producer_sha256": _digest(Path(__file__).read_bytes()),
                "scenario_sha256": scenario_sha256,
                "fixture": fixture,
                "development_seeds": seeds,
                "vocabulary": sorted(vocabulary),
                "max_actions": action_limit,
            }
        )
    )
    baseline_sha256, candidate_sha256 = (
        _digest(_encoded(baseline)),
        _digest(candidate_bytes),
    )
    identity = _digest(
        _encoded(
            {
                "owner_run": client.run,
                "workspace": policy.workspace_id,
                "evaluator": evaluator,
                "baseline": baseline_sha256,
                "candidate": candidate_sha256,
            }
        )
    )
    run = f"local-{identity}"
    root = ledger.root / "local_candidates"
    completion = root / f"{identity}.json"
    if completion.exists():
        saved = json.loads(_read(completion, LIMITS.promotion_local_trace_bytes_max))
        base = [SeedEvaluation.from_payload(row) for row in saved["baseline"]]
        challenger = [SeedEvaluation.from_payload(row) for row in saved["candidate"]]
        for rows, expected_policy, expected_sha, expected_actions in (
            (base, "baseline", baseline_sha256, baseline),
            (challenger, "candidate", candidate_sha256, actions),
        ):
            if [row.seed_id for row in rows] != [str(seed) for seed in seeds] or any(
                row.hillclimb_run_id != run
                or row.evaluator_revision != evaluator
                or row.policy_id != expected_policy
                or row.policy_sha256 != expected_sha
                or row.split.value != "dev"
                or row.withdrawn
                or not row.reward.is_measured
                or type(row.achievements.get("iron")) is not bool
                for row in rows
            ):
                raise ValueError("local_promotion_saved_completion_mismatch")
            for row in rows:
                trace_sha = row.trace_ref.removeprefix("sha256:")
                if not SHA256.fullmatch(trace_sha):
                    raise ValueError("local_promotion_saved_trace_locator_invalid")
                trace = _read(root / "traces" / f"{trace_sha}.json", LIMITS.promotion_local_trace_bytes_max)
                if _digest(trace) != trace_sha:
                    raise ValueError("local_promotion_saved_trace_changed")
                trace_document = json.loads(trace)
                private = trace_document["response"]["state"]["private"]
                seed = int(row.seed_id)
                expected_request = {
                    **fixture,
                    "seed": seed,
                    "world": {**fixture["world"], "seed": seed},
                    "actions": expected_actions,
                }
                if (
                    trace_document["request"] != expected_request
                    or private["seed"] != seed
                    or private["invalid_action_count"] != 0
                    or private["total_reward"] != row.reward.value
                    or (IRON in private["achievements"]) != row.achievements["iron"]
                ):
                    raise ValueError("local_promotion_saved_measurement_mismatch")
    else:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root, prefix=".scenario-") as directory:
            engine = Path(directory) / "scenario"
            engine.write_bytes(scenario_bytes)
            engine.chmod(0o500)
            base = [
                _observe(
                    root,
                    engine,
                    fixture,
                    seed,
                    baseline,
                    run=run,
                    evaluator=evaluator,
                    policy="baseline",
                    policy_sha256=baseline_sha256,
                )
                for seed in seeds
            ]
            challenger = [
                _observe(
                    root,
                    engine,
                    fixture,
                    seed,
                    actions,
                    run=run,
                    evaluator=evaluator,
                    policy="candidate",
                    policy_sha256=candidate_sha256,
                )
                for seed in seeds
            ]
    body = {
        "schema": SCHEMA,
        "status": "completed",
        "split": "dev",
        "local_run": run,
        "evaluator_revision": evaluator,
        "scenario_sha256": scenario_sha256,
        "intended_dev_seeds": seeds,
        "observed_paired_seeds": [int(row.seed_id) for row in challenger],
        "baseline_policy_sha256": baseline_sha256,
        "candidate_policy_sha256": candidate_sha256,
        "baseline": [row.to_dict() for row in base],
        "candidate": [row.to_dict() for row in challenger],
    }
    _publish(completion, _encoded(body))
    payload = {
        "status": "completed",
        "completion_sha256": _digest(_encoded(body)),
        "local_run": run,
        "evaluator_revision": evaluator,
        "paired_seeds": len(seeds),
        "candidate_policy_sha256": candidate_sha256,
    }
    seq, fact = _native_fact(client, run, "experiment.observation", cause, payload)
    timestamp = int(datetime.fromisoformat(fact["at"]).timestamp())
    event = CommittedEvent(
        workspace_id=policy.workspace_id,
        run_id=client.run,
        seq=seq,
        kind=PROMOTION_EVENT_KIND,
        source=SOURCE,
        payload=payload,
        timestamp_seconds=timestamp,
    )
    review = PromotionReviewExecutor(ledger).run_on_next_candidate(
        event=event,
        baseline=base,
        candidate=challenger,
        policy=policy,
        runner_capabilities=RunnerCapabilities(supports_local_confirmation=False),
    )
    return review | {"native_event_seq": seq, "completion": str(completion)}


def record_local_review_decision(
    client: Any,
    workspace: Path,
    ledger: WorkflowLedger,
    *,
    workflow_run_id: str,
    kind: OwnerDecisionKind,
    rationale: str,
) -> dict:
    """Keep the owner's decision tied to the admitted developer-visible revision."""
    _require_workspace(client, workspace)
    if kind not in (
        OwnerDecisionKind.RETAIN_BASELINE,
        OwnerDecisionKind.RECORD_INCONCLUSIVE,
    ):
        raise ValueError("local_promotion_confirmation_requires_separate_approved_job")
    admitted = ledger.open_run(workflow_run_id)
    if (
        admitted.event_source != SOURCE
        or admitted.source_run_id != client.run
        or admitted.event_seq is None
    ):
        raise ValueError("local_promotion_decision_source_mismatch")
    executor = PromotionReviewExecutor(ledger)
    review = executor.inspect_review(workflow_run_id)
    body = {
        "workflow_run_id": workflow_run_id,
        "input_digest": review["input_digest"],
        "kind": kind.value,
        "rationale": rationale,
    }
    decision_id = f"decision-{_digest(_encoded(body))}"
    seq, fact = _native_fact(
        client, decision_id, "core.decision", admitted.event_seq, body
    )
    if not any(
        item["kind"] == kind.value
        and item["rationale"] == rationale
        and item["input_digest"] == review["input_digest"]
        for item in review["owner_decisions"]
    ):
        review = executor.record_owner_decision(
            workflow_run_id=workflow_run_id,
            kind=kind,
            rationale=rationale,
            actor="owner",
            recorded_at_seconds=int(datetime.fromisoformat(fact["at"]).timestamp()),
        )
    return {"native_decision_seq": seq, "receipt": review, "experiments_launched": 0}
