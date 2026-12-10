"""Publish Glyph's native board as a shared Temper source."""

from __future__ import annotations

import json
import time
from dataclasses import replace
from hashlib import sha256
from itertools import islice
from pathlib import Path

from synth_code.brief_store import BriefStore, StoredBriefReceipt
from synth_code.limits import LIMITS
from synth_code.view_intent import (
    VIEW_INTENT_RECEIVED_KIND,
    VIEW_INTENT_RESOLVED_KIND,
    ViewIntent,
    ViewIntentRouter,
)
from synth_code.views import Density, Metric, Metrics, Pill, Style, StyledLine, Table, TableRow
from synth_code.views.comparison import comparison_lines
from synth_code.views.primitives import render_content
from synth_code.visuals_registry import VisualEntry, VisualsRegistry

from synth_code_plugins._sdk.contracts import Health
from synth_code_plugins._sdk.pack import load_pack
from synth_code_plugins._sdk.records import COUNT, NUMBER, record, sequence, text
from synth_code_plugins._sdk.schemas import SchemaCatalog

from .ar_schemas import validate_ar_single, validate_ar_swarm  # release:autoresearch
from .backend.synth_glyph_backend import COUNTS, extract_episode_steps, project_board, project_episode_steps
from .eval_schemas import (
    EPISODE_STEP_SCHEMA,
    EpisodeStep,
    episode_step_from_wire,
    episode_step_to_wire,
    validate_episode_steps,
    validate_eval_board,
)
from .host_proxy import GlyphHostMCPProxy
from .optimizer_resources import project_optimizer_resources
from .resource_views import render_resource_spec
from .recipe_host import (
    SAVED_VIEW_SCHEMA,
    STUDIO_VIEW_SCHEMA,
    AuthoredView,
    BlindReaderClaim,
    CandidateApplyReceipt,
    RecipeHost,
    SavedViewReceipt,
    StudioView,
    apply_authored_view_to_candidate,
    load_authored_view,
    save_authored_view,
    validate_authored_view,
    validate_studio_view,
    verify_authored_view,
)
from .studio_views import (
    DOMAIN_MARK_KINDS,
    STUDIO_MARK_KINDS,
    STUDIO_VIEW_KINDS,
    SUPPORTED_MARK_KINDS,
    StudioStepController,
    StudioUnavailable,
    StudioViewFrame,
    StudioViewKind,
    render_achievement_diff,
    render_achievement_heatmap,
    render_aligned_rollouts,
    render_filmstrip_wall,
    render_storyboard_view,
    render_studio_mark,
    studio_available,
)
from .specs import (
    read_spec,
    render_episode,
    render_evidence,
    render_inspect_hint,
    render_spec,
    render_widgets,
)
from .view_authoring import (
    AUTHOR_GLYPH_VIEW_TOOL_SCHEMA,
    AuthorViewReceipt,
    ViewAuthoringError,
    author_glyph_view,
    dispatch_author_glyph_view,
)

__all__ = [
    "AUTHOR_GLYPH_VIEW_TOOL_SCHEMA",
    "DOMAIN_MARK_KINDS",
    "EPISODE_STEP_SCHEMA",
    "PACK",
    "SAVED_VIEW_SCHEMA",
    "STUDIO_MARK_KINDS",
    "STUDIO_VIEW_KINDS",
    "STUDIO_VIEW_SCHEMA",
    "SUPPORTED_MARK_KINDS",
    "VIEW_INTENT_RECEIVED_KIND",
    "VIEW_INTENT_RESOLVED_KIND",
    "AuthorViewReceipt",
    "AuthoredView",
    "BlindReaderClaim",
    "BriefStore",
    "CandidateApplyReceipt",
    "EpisodeStep",
    "GlyphHostMCPProxy",
    "RecipeHost",
    "SavedViewReceipt",
    "StoredBriefReceipt",
    "StudioStepController",
    "StudioUnavailable",
    "StudioView",
    "StudioViewFrame",
    "StudioViewKind",
    "ViewAuthoringError",
    "ViewIntent",
    "ViewIntentRouter",
    "VisualEntry",
    "VisualsRegistry",
    "apply_authored_view_to_candidate",
    "author_glyph_view",
    "dispatch_author_glyph_view",
    "episode_step_from_wire",
    "episode_step_to_wire",
    "extract_episode_steps",
    "load_authored_view",
    "project_episode_steps",
    "read_board",
    "render_achievement_diff",
    "render_achievement_heatmap",
    "render_aligned_rollouts",
    "render_filmstrip_wall",
    "render_storyboard_view",
    "render_studio_mark",
    "save_authored_view",
    "studio_available",
    "validate_authored_view",
    "validate_episode_steps",
    "validate_studio_view",
    "verify_authored_view",
]

# AR-single/AR-swarm snapshots (deferred to v0.0.4, SYN-6466). A release that ships their views
# validates them here; a release without `autoresearch` drops them before any view sees them.
_AR_SNAPSHOTS: dict = {}
_AR_SNAPSHOTS.update(ar_single=validate_ar_single, ar_swarm=validate_ar_swarm)  # release:autoresearch


def present(view, fact, frame, selected, *, highlight_measurement=False):
    data = fact | frame
    if view == "glyph-local-review":
        review = data.get("local_review")
        if not review:
            return Pill("Local development review", "Unavailable")
        rows = []
        withdrawn = set(review["withdrawn_seeds"])
        for pair in review["pairs"]:
            iron = " → ".join("yes" if attained else "no" for attained in pair["iron"])
            baseline, candidate = pair["reward"]
            seed = pair["seed"]
            label = f"{seed} · withdrawn" if seed in withdrawn else seed
            rows.append(TableRow((label, str(baseline), str(candidate), iron), key=seed))
        return Table(("Seed", "Baseline", "Candidate", "Iron"), tuple(rows))
    if view == "glyph-pill":
        ended = data.get("ended", "—")
        planned = data.get("planned", "—")
        return Pill(f"Glyph {ended}/{planned}", data.get("status", "unknown"))
    if view == "glyph-trials":
        return Table(
            ("Attempt", "State"),
            tuple(
                TableRow((row["id"], row["status"]), key=row["id"])
                for row in data.get("trials", ())
            ),
        )
    if view == "glyph-status" and (progress := data.get("hillclimb")) and not data.get("planned"):
        # External producers count rollouts independently of Glyph's local trial fold.
        counters = [
            Metric(label, value.replace("_", " ") if isinstance(value, str) else value)
            for key, label in (("lifecycle", "Status"), ("phase", "Phase"),
                               ("rollouts_completed", "Rollouts completed"), ("in_flight", "In flight"))
            if (value := progress.get(key)) is not None
        ]
    else:
        counters = [Metric(key.title(), data.get(key)) for key in COUNTS]
    measurements = [
        Metric(item["name"], item["value"]) for item in data.get("metrics", ())
    ]
    if highlight_measurement:
        return Metrics(tuple(measurements[:1] + counters + measurements[1:]))
    return Metrics(tuple(counters + measurements))


def responsive(view, fact, frame, context):
    if view == "glyph-local-review" and (review := (fact | frame).get("local_review")):
        state = review["input_status"].replace("_", " ")
        verdict = review["verdict"].replace("_", " ")
        decision = review["decision"].replace("_", " ")
        summary = [
            StyledLine("Local development review", Style.HEADING),
            StyledLine(f"{verdict} · {state}"),
            StyledLine(f"Decision · {decision}"),
        ]
        yield from summary[:context.rows]
        if context.rows > len(summary):
            yield from render_content(
                present(view, fact, frame, context.selected_key),
                replace(context, rows=context.rows - len(summary)),
            )
        return
    if view == "glyph-resources":
        yield from islice(
            render_resource_spec(fact | frame, context, compact=context.density is Density.COMPACT),
            context.rows,
        )
        return
    if view == "glyph-evidence":
        data = fact | frame
        yield from render_evidence(data, context)
        return
    if view in ("glyph-job", "glyph-job-pill"):
        data = fact | frame
        compact = view == "glyph-job-pill" or (
            context.density is Density.COMPACT and ("held-out" in data["spec"]["pill"]
                or (data["spec"].get("focus") == "best-vs-seed" and data.get("hillclimb") and not data["planned"]))
        )
        if not compact and (comparison := getattr(context, "comparison", None) or data["spec"].get("comparison")):
            yield from comparison_lines(data, comparison, context)
            return
        episode = () if compact else render_episode(data, context)
        if episode:
            yield from episode
            if context.rows > len(episode):
                yield from render_inspect_hint(data, episode, context)
            return
        summary = tuple(islice(render_spec(data, context, compact=compact), context.rows))
        yield from summary
        remaining = context.rows - len(summary)
        if compact or not remaining:
            return
        widgets = tuple(render_widgets(data, replace(context, rows=remaining)))
        yield from widgets
        if remaining > len(widgets):
            yield from render_inspect_hint(data, (*summary, *widgets), context)
        return
    content = present(
        view, fact, frame, context.selected_key,
        highlight_measurement=view == "glyph-status" and context.rows <= len(COUNTS),
    )
    yield from render_content(content, context)


def read_board(path, *, required_workload=None):
    path = Path(path)
    profile, data = project_board(
        path, required_workload=required_workload, include_resource_receipt=True
    )
    resource_receipt = data.pop("resource_receipt", None)
    if "hillclimb" in data:
        progress = data["hillclimb"]
        history_keys = _OPTIMIZER_HISTORY["properties"]
        history = {key: progress[key] for key in history_keys if key in progress}
        if history:
            _HILLCLIMB_CATALOG.encode("optimizer-history", data["run"], history, 8192)
        obs_keys = _PROGRESS_OBSERVATIONS["properties"]
        ev_keys = _PROGRESS_EVIDENCE["properties"]
        diagnostic_keys = _PROGRESS_DIAGNOSTICS["properties"]
        diagnostics = {key: progress[key] for key in diagnostic_keys if key in progress}
        if diagnostics:
            _HILLCLIMB_CATALOG.encode("progress-diagnostics", data["run"], diagnostics, 1024)
            receipt = diagnostics.get("failure_receipt")
            if receipt is not None and receipt["producer_run"] != data["run"]:
                raise ValueError("GEPA failure receipt belongs to another run")
        gepa_ai_keys = _PROGRESS_GEPA_AI["properties"]
        observations = {key: progress[key] for key in obs_keys if key in progress}
        evidence = {key: progress[key] for key in ev_keys if key in progress}
        gepa_ai = {key: progress[key] for key in gepa_ai_keys if key in progress}
        extra_keys = history_keys.keys() | obs_keys.keys() | ev_keys.keys() | diagnostic_keys.keys() | gepa_ai_keys.keys()
        base_progress = {key: value for key, value in progress.items() if key not in extra_keys}
        if isinstance(base_progress.get("lineage"), list):
            stripped_lineage = []
            for row in base_progress["lineage"]:
                if isinstance(row, dict):
                    detail = {k: v for k, v in row.items() if k not in {"parent", "candidate", "disposition"}}
                    if detail:
                        _HILLCLIMB_CATALOG.encode("lineage-detail", data["run"], detail, 8192)
                    stripped_lineage.append({
                        k: row[k] for k in ("parent", "candidate", "disposition") if k in row
                    })
                else:
                    stripped_lineage.append(row)
            base_progress["lineage"] = stripped_lineage
        _HILLCLIMB_CATALOG.encode("progress", data["run"], base_progress, 16384)
        if observations:
            _HILLCLIMB_CATALOG.encode("progress-observations", data["run"], observations, 8192)
            visual = observations.get("gepa_visual_evidence")
            if visual is not None and visual["run_id"] != data["run"]:
                raise ValueError("GEPA visual provenance belongs to another run")
        if evidence:
            _HILLCLIMB_CATALOG.encode("progress-evidence", data["run"], evidence, 16384)
        if gepa_ai:
            _HILLCLIMB_CATALOG.encode("progress-gepa-ai", data["run"], gepa_ai, 16384)
    for key in ("ar_single", "ar_swarm"):
        if key not in data:
            continue
        validate = _AR_SNAPSHOTS.get(key)
        if validate is None:
            data = {name: value for name, value in data.items() if name != key}
        else:
            validate(data["run"], data[key])
    if "eval" in data:
        validate_eval_board(data["run"], data["eval"])
    if resource_receipt is not None:
        projected = project_optimizer_resources(data, resource_receipt)
        if projected is not None:
            data["resource_view"] = projected.to_dict()
    return {"spec": read_spec(path, profile), **data}


def follow(source, endpoint, *, required_workload=None):
    if not endpoint:
        raise ValueError("Glyph requires a run directory or producer file")
    path = Path(endpoint).resolve(strict=True)
    previous = None
    heard = time.monotonic()
    while True:
        payload = read_board(path, required_workload=required_workload)
        if source.spec.dialect_version == 1:
            payload.pop("hillclimb", None)
            payload.pop("ar_single", None)
            payload.pop("ar_swarm", None)
            payload.pop("eval", None)
            payload.pop("episode_steps", None)
            payload.pop("map_rollout", None)
            payload.pop("trial_maps", None)
            payload.pop("resource_view", None)
        if previous is None:
            source.bind_job(payload["run"], {"run": payload["run"]})
            source.health(Health.CONNECTED)
        elif payload["run"] != previous["run"]:
            raise ValueError("Glyph run identity changed while following its source")
        if payload != previous:
            # The revision includes its predecessor so a return to an older board
            # still becomes the latest fact and survives a daemon restart.
            snapshot = source.gateway.send("source.snapshot", source=source.identity)
            latest = snapshot.get("facts", {}).get("state", {}).get("fact", {})
            if latest.get("payload") != payload:
                wire = json.dumps([latest.get("id"), payload], sort_keys=True).encode()
                source.fact(
                    f"{source.job_key}-{sha256(wire).hexdigest()[:32]}", payload
                )
            source.update(payload)
            previous = payload
            heard = time.monotonic()
        elif time.monotonic() - heard >= LIMITS.source_heartbeat_seconds:
            # An unchanged board sends no frame; the heartbeat keeps the daemon from
            # declaring a live producer silent (rust_source_silent_seconds).
            source.health(Health.CONNECTED)
            heard = time.monotonic()
        time.sleep(1)


BOARD_SCHEMA = record(
    run=text(128),
    status=text(32),
    spec={"type": "object"},
    map=sequence(text(96), 24),
    **dict.fromkeys(COUNTS, COUNT),
    trials=sequence(record(("id", "status"), id=text(95), status=text(64)), 64),
    metrics=sequence(record(("name", "value"), name=text(256), value=NUMBER), 256),
)


def _optional(schema):
    return {**schema, "type": [schema["type"], "null"]}


_SEQ = {"type": "integer", "minimum": 0}
_PROGRESS = record(
    (
        "cursor",
        "lifecycle",
        "seed_score",
        "best_score",
        "score_curve",
        "lineage",
        "spend_micros",
        "subscription_window",
        "held_out",
        "failures",
    ),
    cursor=_SEQ,
    lifecycle=_optional(text(32)),
    seed_score=NUMBER,
    best_score=NUMBER,
    score_curve=_optional(
        sequence(record(("seq", "score"), seq=_SEQ, score=NUMBER), 64)
    ),
    lineage=_optional(
        sequence(
            record(
                ("parent", "candidate", "disposition"),
                parent=_optional(text(95)),
                candidate=_optional(text(95)),
                disposition=text(48),
            ),
            32,
        )
    ),
    spend_micros=_optional(_SEQ),
    failures=_optional(_SEQ),
    rollouts_completed=_optional(_SEQ),
    subscription_window=_optional(
        record(
            ("used_percent", "reset_at"),
            used_percent=NUMBER,
            reset_at=_optional(text(32)),
        )
    ),
    held_out=_optional(
        record(
            ("mean_delta", "pairs", "ci_low", "ci_high"),
            mean_delta=NUMBER,
            pairs=_optional(_SEQ),
            ci_low=NUMBER,
            ci_high=NUMBER,
            ci_method=_optional(text(48)),
            score=NUMBER,
        )
    ),
)
_CANDIDATE_SUMMARY = record(("id",), id=text(95), score=NUMBER)
_LINEAGE_DETAIL = record(
    reason=_optional(text(256)),
    parent_score=NUMBER,
    candidate_score=NUMBER,
    rollout=_optional(text(95)),
    trial_id=_optional(text(95)),
    diff=sequence(text(512), 32),
    lineage_status=_optional(text(48)),
    example_deltas=sequence(
        record(
            ("example", "delta"),
            example=text(95),
            parent=NUMBER,
            candidate=NUMBER,
            delta=NUMBER,
        ),
        LIMITS.gepa_ai_glyph_example_deltas_max,
    ),
    feedback=sequence(
        text(LIMITS.gepa_ai_glyph_feedback_chars),
        LIMITS.gepa_ai_glyph_feedback_rows,
    ),
)
_OPTIMIZER_HISTORY = record(
    decision_counts=record(
        ("frontier_accepted", "minibatch_rejected", "preparation_rejected"),
        frontier_accepted=_SEQ, minibatch_rejected=_SEQ, preparation_rejected=_SEQ,
    ),
    last_observation=record(
        ("observed_at", "event_seq"), observed_at=NUMBER, event_seq=_SEQ,
        phase=_optional(text(LIMITS.hillclimb_glyph_decision_chars_max)),
        candidate=_optional(text(95)), disposition=_optional(text(64)),
    ),
)
_PROGRESS_OBSERVATIONS = record(
    observed_dev=NUMBER,
    selected_dev=NUMBER,
    paired_policies=record(("selected", "seed"), selected=text(95), seed=text(95)),
    score_curve_kind={"const": "completed_validation"},
    gepa_visual_evidence=record(
        ("run_id", "event_seq", "evidence_schema"),
        run_id=text(36),
        event_seq=_SEQ,
        evidence_schema={"const": "hillclimb.gepa-evidence.v1"},
    ),
    observed_dev_curve=sequence(record(("seq", "score"), seq=_SEQ, score=NUMBER), 64),
    in_flight=_optional(_SEQ),
    spend_state={"enum": ["unavailable", "unknown", "in_doubt"]},
    unpriced_ops=_SEQ,
    incumbent=_CANDIDATE_SUMMARY,
    challenger=_CANDIDATE_SUMMARY,
    phase=_optional(text(LIMITS.hillclimb_glyph_decision_chars_max)),
    reason=_optional(text(LIMITS.provider_fault_cause_chars)),
)
_PROGRESS_GEPA_AI = record(
    objective_name=_optional(text(64)),
    active_candidates=_optional(_SEQ),
    iteration=_optional(_SEQ),
    eval_budget=_optional(record(used=_optional(_SEQ), total=_optional(_SEQ))),
    splits=_optional(
        record(
            train=_optional(text(64)),
            validation=_optional(text(64)),
            held_out=_optional(text(64)),
            present=sequence(text(64), 8),
            missing=sequence(text(64), 8),
        )
    ),
    frontier=sequence(
        record(
            ("id",),
            id=text(95),
            score=NUMBER,
            parent=_optional(text(95)),
            source=_optional(text(32)),
        ),
        LIMITS.gepa_ai_glyph_frontier_rows,
    ),
)
_PROGRESS_DIAGNOSTICS = record(
    failure_receipt=record(
        ("producer_run", "effect_id", "request_sha256", "receipt_sha256", "role", "failure_class", "attempts"),
        producer_run=text(36),
        effect_id=text(78),
        request_sha256=text(64),
        receipt_sha256=text(64),
        role=text(64),
        failure_class=text(64),
        attempts=_SEQ,
        detail=_optional(text(LIMITS.provider_fault_cause_chars)),
    ),
    failure_receipt_refusal={"enum": [
        "operation_identity_mismatch", "ledger_unavailable", "receipt_unavailable",
        "receipt_invalid", "receipt_hash_mismatch",
    ]},
)
_PROGRESS_EVIDENCE = record(
    paired_worlds=sequence(
        record(
            ("world", "delta"),
            world=text(95),
            delta=NUMBER,
            champion=NUMBER,
            seed=NUMBER,
            seed_rollout=text(95),
            champion_rollout=text(95),
            seed_achievements=sequence(text(95), 67),
            champion_achievements=sequence(text(95), 67),
            rollout=_optional(text(95)),
        ),
        32,
    ),
    failed_attempts=sequence(
        record(
            ("reason",),
            reason=text(256),
            # The producer's typed failure code (``evaluator_error``); shown beside the reason.
            code=_optional(text(64)),
            candidate=_optional(text(95)),
            world=_optional(text(95)),
            rollout=_optional(text(95)),
        ),
        32,
    ),
    trial_maps=sequence(
        record(
            ("trial", "rows"),
            trial=text(95),
            rows=sequence(text(96), 24),
            step=_optional(_SEQ),
            rollout=_optional(text(95)),
        ),
        32,
    ),
    policy_diffs=sequence(
        record(
            ("candidate", "diff"),
            candidate=text(95),
            diff=sequence(text(512), 32),
        ),
        32,
    ),
)
_HILLCLIMB_CATALOG = SchemaCatalog(
    "glyph",
    {
        "progress": _PROGRESS,
        "optimizer-history": _OPTIMIZER_HISTORY,
        "progress-observations": _PROGRESS_OBSERVATIONS,
        "progress-evidence": _PROGRESS_EVIDENCE,
        "progress-diagnostics": _PROGRESS_DIAGNOSTICS,
        "progress-gepa-ai": _PROGRESS_GEPA_AI,
        "lineage-detail": _LINEAGE_DETAIL,
    },
)
_BOARD_SCHEMA_V2 = {
    **BOARD_SCHEMA,
    "properties": {
        **BOARD_SCHEMA["properties"],
        "hillclimb": {"type": "object"},
        "ar_single": {"type": "object"},
        "ar_swarm": {"type": "object"},
        "eval": {"type": "object"},
        "episode_steps": {"type": "object"},
        "map_rollout": text(95),
        "trial_maps": {"type": "object"},
        "local_review": {"type": "object"},
        "resource_view": {"type": "object"},
    },
}


PACK = load_pack(
    __name__,
    {
        "trial-key": text(95),
        "glyph-state": BOARD_SCHEMA,
        "glyph-state-v2": _BOARD_SCHEMA_V2,
    },
    present,
    follow,
    launch_receipts=True,
    responsive=responsive,
)
