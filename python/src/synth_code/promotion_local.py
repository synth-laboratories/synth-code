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

from . import bubblewrap, bubblewrap_filter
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

__all__ = [
    "LocalPromotionRefused",
    "correct_local_review",
    "present_local_review",
    "record_local_review_decision",
    "run_local_promotion",
]

SCHEMA = "synth.hillclimb.local-candidate-completion.v1"
SOURCE = "local-craftax-development"
RUNNER = "craftax-scenario-actions.v1"
IRON = "collect_iron"
CAP = LIMITS.hillclimb_glyph_heldout_pairs_max
SHA256 = re.compile(r"[a-f0-9]{64}")


class LocalPromotionRefused(ValueError):
    """An expected refusal of local promotion input or custody."""

    def __init__(self, code: str) -> None:
        self.code = code.partition(":")[0]
        super().__init__(code)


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
        raise LocalPromotionRefused("local_promotion_invalid_action_roster")
    return raw


def _candidate_actions(data: bytes, vocabulary: set[str], maximum: int) -> list[str]:
    # This producer owns its evaluator. Candidate Python remains data and
    # cannot monkeypatch reward/achievement collection or the scenario runner.
    try:
        statements = ast.parse(data, filename="policy.py").body
    except (SyntaxError, ValueError, RecursionError) as error:
        raise LocalPromotionRefused(
            "local_promotion_invalid_candidate_syntax"
        ) from error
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
        raise LocalPromotionRefused("local_promotion_requires_literal_actions_policy")
    try:
        actions = ast.literal_eval(statements[0].value)
    except (ValueError, TypeError, RecursionError) as error:
        raise LocalPromotionRefused(
            "local_promotion_requires_literal_actions_policy"
        ) from error
    return _validate_actions(actions, vocabulary, maximum)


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
        raise LocalPromotionRefused("local_promotion_invalid_development_seed_roster")
    sealed = task["seeds"].get("heldout", ())
    if set(train).intersection(sealed):
        raise LocalPromotionRefused("local_promotion_development_sealed_seed_overlap")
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
        raise LocalPromotionRefused("local_promotion_invalid_evaluator_task")
    vocab = set(vocabulary)
    incumbent = _validate_actions(task["incumbent"], vocab, maximum)
    return fixture, sorted(train), incumbent, vocab, maximum


def _scenario(engine: Path, request: dict) -> dict:
    if sys.platform != "linux":
        raise LocalPromotionRefused(
            "local_promotion_evaluator_requires_linux_bubblewrap"
        )
    try:
        bwrap = bubblewrap.require()
    except bubblewrap.SandboxRefused as error:
        raise LocalPromotionRefused(str(error)) from error
    command = [
        bwrap,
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
            bubblewrap_filter.closed([*command, "--", "/scenario"]),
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
        raise LocalPromotionRefused("local_promotion_engine_trace_exceeds_bound")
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
        raise LocalPromotionRefused(
            f"local_promotion_episode_incomplete:{policy}:seed-{seed}"
        )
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
        raise LocalPromotionRefused("local_promotion_attachment_workspace_mismatch")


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
        raise LocalPromotionRefused("local_promotion_native_fact_mismatch")
    return seq, fact


def run_local_promotion(
    client: Any,
    workspace: Path,
    ledger: WorkflowLedger,
    policy: WorkspacePolicy | None,
    *,
    task: Path,
    candidate: Path,
    scenario: Path,
    scenario_sha256: str,
    cause: int,
    route: str | None = None,
) -> dict:
    """Evaluate one complete local development pair set, then admit its committed fact."""
    _require_workspace(client, workspace)
    definition = ledger.get_revision(ledger.active_revision())
    workspace_id = definition.origin.get("workspace_id")
    if (
        definition.workflow_id != PROMOTION_WORKFLOW_SLUG
        or not workspace_id
        or (policy is not None and workspace_id != policy.workspace_id)
        or (policy is None and route is None)
    ):
        raise LocalPromotionRefused("local_promotion_requires_saved_workspace_review")
    if not SHA256.fullmatch(scenario_sha256):
        raise LocalPromotionRefused("local_promotion_scenario_pin_required")
    if not task.resolve().is_relative_to(
        workspace.resolve()
    ) or not candidate.resolve().is_relative_to(workspace.resolve()):
        raise LocalPromotionRefused("local_promotion_inputs_outside_workspace")
    maximum = LIMITS.workspace_evaluator_input_bytes_max
    fixture, seeds, baseline, vocabulary, action_limit = _dev_task(_read(task, maximum))
    try:
        candidate_bytes = _read(candidate, maximum)
    except (OSError, ValueError) as error:
        raise LocalPromotionRefused("local_promotion_invalid_candidate_file") from error
    actions = _candidate_actions(candidate_bytes, vocabulary, action_limit)
    scenario_bytes = _read(scenario, LIMITS.workspace_evaluator_grader_bytes_max)
    if _digest(scenario_bytes) != scenario_sha256:
        raise LocalPromotionRefused("local_promotion_scenario_pin_mismatch")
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
                "workspace": workspace_id,
                **({"route": route} if route is not None else {}),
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
                raise LocalPromotionRefused("local_promotion_saved_completion_mismatch")
            for row in rows:
                trace_sha = row.trace_ref.removeprefix("sha256:")
                if not SHA256.fullmatch(trace_sha):
                    raise LocalPromotionRefused(
                        "local_promotion_saved_trace_locator_invalid"
                    )
                trace = _read(
                    root / "traces" / f"{trace_sha}.json",
                    LIMITS.promotion_local_trace_bytes_max,
                )
                if _digest(trace) != trace_sha:
                    raise LocalPromotionRefused("local_promotion_saved_trace_changed")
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
                    raise LocalPromotionRefused(
                        "local_promotion_saved_measurement_mismatch"
                    )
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
    if route is not None:
        payload.update(schema=SCHEMA, ledger=route)
    seq, fact = _native_fact(client, run, "experiment.observation", cause, payload)
    if policy is None:
        return {"native_event_seq": seq, "completion": str(completion)}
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
        raise LocalPromotionRefused(
            "local_promotion_confirmation_requires_separate_approved_job"
        )
    admitted = ledger.open_run(workflow_run_id)
    if (
        admitted.event_source != SOURCE
        or admitted.source_run_id != client.run
        or admitted.event_seq is None
    ):
        raise LocalPromotionRefused("local_promotion_decision_source_mismatch")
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
    _publish_panel(client, ledger, workflow_run_id, mount=False)
    return {"native_decision_seq": seq, "receipt": review, "experiments_launched": 0}


def _retained_review(
    client: Any, ledger: WorkflowLedger, workflow_run_id: str
) -> tuple[dict, dict, int, str]:
    """Bind presentation to the exact developer-only completion in the owner journal."""
    admitted = ledger.open_run(workflow_run_id)
    if (
        admitted.event_source != SOURCE
        or admitted.source_run_id != client.run
        or admitted.event_seq is None
    ):
        raise LocalPromotionRefused("local_promotion_presentation_source_mismatch")
    fact = research_event(client.event(admitted.event_seq))
    if fact["kind"] != "experiment.observation" or fact["run"] != client.run:
        raise LocalPromotionRefused("local_promotion_native_fact_mismatch")
    summary = json.loads(fact["payload"]["summary"])
    body = _completion(ledger, summary)
    review = PromotionReviewExecutor(ledger).inspect_review(workflow_run_id)
    if (
        body["evaluator_revision"] != review["evaluator_revision"]
        or body["candidate_policy_sha256"] != review["candidate_policy_sha256"]
        or review["hillclimb_run_id"] != body["local_run"]
    ):
        raise LocalPromotionRefused("local_promotion_saved_completion_mismatch")
    return body, review, admitted.event_seq, summary["completion_sha256"]


def _completion(ledger: WorkflowLedger, summary: dict) -> dict:
    local_run = summary["local_run"]
    identity = local_run.removeprefix("local-")
    if not local_run.startswith("local-") or not SHA256.fullmatch(identity):
        raise LocalPromotionRefused("local_promotion_saved_completion_mismatch")
    raw = _read(
        ledger.root / "local_candidates" / f"{identity}.json",
        LIMITS.promotion_local_trace_bytes_max,
    )
    body = json.loads(raw)
    if (
        _digest(raw) != summary["completion_sha256"]
        or body["schema"] != SCHEMA
        or body["status"] != "completed"
        or body["split"] != "dev"
        or body["local_run"] != local_run
        or body["evaluator_revision"] != summary["evaluator_revision"]
        or body["candidate_policy_sha256"] != summary["candidate_policy_sha256"]
    ):
        raise LocalPromotionRefused("local_promotion_saved_completion_mismatch")
    return body


def _publish_panel(
    client: Any,
    ledger: WorkflowLedger,
    workflow_run_id: str,
    *,
    mount: bool,
) -> dict | None:
    from synth_code_plugins._sdk.pack import SourcePublisher
    from synth_code_plugins._sdk.tools import PackLoadError, packs

    source = f"local-review-{_digest(workflow_run_id.encode())[:32]}"
    layout = client.send("ui_manage", action="observe", args={})
    mounted = any(item["source_id"] == source for item in layout["layout"]["mounts"])
    if not mounted and not mount:
        return None
    try:
        pack = packs(include={"glyph"}).get("glyph")
    except PackLoadError as error:
        raise LocalPromotionRefused("local_promotion_glyph_unavailable") from error
    if pack is None:
        raise LocalPromotionRefused("local_promotion_glyph_unavailable")
    body, review, observation, completion_sha256 = _retained_review(
        client, ledger, workflow_run_id
    )
    withdrawn = set(review["coverage"]["withdrawn_seeds"])
    for item in review["affected_findings"]:
        if item.startswith("seed:"):
            withdrawn.add(item.split(":", 2)[1])
    rows = []
    for baseline, candidate in zip(body["baseline"], body["candidate"], strict=True):
        rows.append(
            {
                "seed": baseline["seed_id"],
                "reward": [baseline["reward"]["value"], candidate["reward"]["value"]],
                "iron": [
                    baseline["achievements"]["iron"]["value"],
                    candidate["achievements"]["iron"]["value"],
                ],
            }
        )
    decision = (
        review["owner_decisions"][-1]["kind"]
        if review["owner_decisions"]
        else "unrecorded"
    )
    details = {
        "workflow_run_id": workflow_run_id,
        "observation_seq": observation,
        "completion_sha256": completion_sha256,
        "candidate": body["candidate_policy_sha256"],
        "revision": body["evaluator_revision"],
        "verdict": review["verdict"],
        "input_status": review["input_status"],
        "decision": decision,
        "pairs": rows,
        "withdrawn_seeds": sorted(withdrawn),
    }
    payload = {
        "run": body["local_run"],
        "status": "completed",
        "spec": {},
        "map": [],
        "ended": 0,
        "planned": 0,
        "judged": 0,
        "queued": 0,
        "running": 0,
        "trials": [],
        "metrics": [],
        "local_review": details,
    }
    publisher = SourcePublisher(client, pack, "glyph", identity=source)
    publisher.register()
    snapshot = client.send("source.snapshot", source=source)
    latest = snapshot.get("facts", {}).get("state", {}).get("fact", {})
    if latest.get("payload") != payload:
        identity = _digest(_encoded([latest.get("id"), payload]))
        publisher.fact(f"local-review-{identity}", payload)
    if not mounted:
        current = client.send("ui_manage", action="observe", args={})
        client.send(
            "ui_manage",
            action="apply",
            args={
                "expected_revision": current["revision"],
                "changes": [
                    {
                        "change": "mount",
                        "mount": {
                            "id": source,
                            "source_id": source,
                            "view_id": "glyph-local-review",
                            "slot": "right.top",
                            "density": "full",
                        },
                    }
                ],
            },
        )
    return {"source": source, "view": "glyph-local-review", "review": details}


def present_local_review(
    client: Any, workspace: Path, ledger: WorkflowLedger, workflow_run_id: str
) -> dict | None:
    _require_workspace(client, workspace)
    return _publish_panel(client, ledger, workflow_run_id, mount=True)


def correct_local_review(
    client: Any,
    workspace: Path,
    ledger: WorkflowLedger,
    *,
    workflow_run_id: str,
    seed_ids: list[str],
    reason: str,
) -> dict:
    _require_workspace(client, workspace)
    body, _, observation, _ = _retained_review(client, ledger, workflow_run_id)
    seeds = sorted(set(seed_ids))
    if not seeds or not set(seeds).issubset(
        str(seed) for seed in body["observed_paired_seeds"]
    ):
        raise LocalPromotionRefused(
            "local_promotion_correction_seed_not_in_development"
        )
    if not reason.strip():
        raise LocalPromotionRefused("local_promotion_correction_reason_required")
    data = {"workflow_run_id": workflow_run_id, "seeds": seeds, "reason": reason}
    identity = f"correction-{_digest(_encoded(data))}"
    seq, _ = _native_fact(client, identity, "experiment.observation", observation, data)
    executor = PromotionReviewExecutor(ledger)
    corrected = executor.withdraw_or_correct_observation(
        workflow_run_id=workflow_run_id,
        seed_ids=seeds,
        reason=reason,
        replacement_event_seq=seq,
    )
    _publish_panel(client, ledger, workflow_run_id, mount=False)
    return {
        "native_correction_seq": seq,
        "receipt": corrected,
        "experiments_launched": 0,
    }
