"""Inspect a pinned Banking77 callback aggregate and retain its exact findings."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

from . import cohort_selection as cohort
from .limits import LIMITS

_SCHEMA = "synth-code.gepa-ai-callback-receipts.v1"
_SPLIT = "val_pareto"
_MAX_RECEIPT_BYTES = LIMITS.contributor_callback_receipt_bytes_max


def parsers(verbs):
    for label in ("contributors", "freeze-finding", "correct-finding"):
        command = verbs.add_parser(label)
        if label != "contributors":
            command.add_argument("file", type=Path)
        command.add_argument("--callbacks", required=True, type=Path)
        command.add_argument("--sha256", required=True)
        command.add_argument("--baseline", required=True, type=int)
        command.add_argument("--candidate", required=True, type=int)
        if label != "correct-finding":
            command.add_argument("--role", choices=tuple(role.value for role in cohort.ContributorRole))
        if label == "contributors":
            command.add_argument("--cursor")
            command.add_argument("--page-size", type=int, default=LIMITS.client_event_page_rows)
        if label == "correct-finding":
            command.add_argument("--reason", required=True)
            command.add_argument("--out", required=True, type=Path)
    command = verbs.add_parser("compare-contributors")
    command.add_argument("file", type=Path)
    command.add_argument("--sha256", required=True)
    command.add_argument("--columns", type=int)
    command = verbs.add_parser("open-finding")
    command.add_argument("file", type=Path)
    command.add_argument("--viewer-id", required=True)
    command.add_argument("--descending", action="store_true")
    command.add_argument("--focus")
    command.add_argument("--draft", default="")
    command.add_argument("--placement", default="side")


def _callback_rows(receipts, baseline: int, candidate: int):
    found = {}
    for receipt in receipts:
        event = receipt["event"]
        index = event.get("candidate_idx")
        if receipt["callback"] == "on_valset_evaluated" and index in (baseline, candidate):
            if index in found:
                raise ValueError("Duplicate selected candidate callback")
            found[index] = receipt
    left, right = found[baseline], found[candidate]
    if (
        left["dropped"] or right["dropped"]
        or left["cursor"] >= right["cursor"]
        or baseline not in right["event"]["parent_ids"]
    ):
        raise ValueError("Selected candidates must be an ordered parent and child")
    return left, right


def _score_rows(left, right, population):
    for side in (left, right):
        event = side["event"]
        if not set(event["scores_by_val_id"]) <= set(population) or event["total_valset_size"] != len(population):
            raise ValueError("Selected callback population differs from the recorded roster")

    def score(receipt, position):
        values = receipt["event"]["scores_by_val_id"]
        return cohort.Measurement.measured(values[position]) if position in values else (
            cohort.Measurement.unavailable("case_not_measured")
        )

    for position, key in population.items():
        a, b = score(left, position), score(right, position)
        delta = b.value - a.value if a.is_measured and b.is_measured else None
        if delta is None:
            status, role = cohort.ContributorStatus.UNAVAILABLE, cohort.ContributorRole.UNMATCHED
        else:
            status = cohort.ContributorStatus.INCLUDED
            role = (
                cohort.ContributorRole.GAIN if delta > 0 else
                cohort.ContributorRole.LOSS if delta < 0 else cohort.ContributorRole.TIE
            )
        yield cohort.ContributorRecord(
            key, status, role, a, b, delta, key.entity_id,
            cohort.canonical_digest({
                "case": key.to_payload(), "baseline": a.to_payload(), "candidate": b.to_payload(),
                "receipt_cursors": [left["cursor"], right["cursor"]],
            }),
        )


def _read_pinned(path: Path, expected: str):
    with path.open("rb") as source:
        raw = source.read(_MAX_RECEIPT_BYTES + 1)
    if len(raw) > _MAX_RECEIPT_BYTES or hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError("Producer file exceeds the receipt limit or does not match its digest")
    return json.loads(raw)


def _tradeoff(path: Path, digest: str, columns: int | None):
    from .views.comparison import render_cross_source_lines

    document = _read_pinned(path, digest)
    keys = ("primary_baseline", "primary_candidate", "secondary_baseline", "secondary_candidate")
    if document.get("schema") != "synth.cross-source-inputs.v1" or set(document) != {"schema", *keys}:
        raise ValueError("Expected a digest-pinned cross-source input document")

    def series(raw):
        return cohort.SourceSeries(**(raw | {
            "join_key_spec": cohort.JoinKeySpec.from_payload(raw["join_key_spec"]),
            "evaluator_conditions": tuple(raw["evaluator_conditions"].items()),
            "rows": tuple(cohort.SourceRow(**(row | {
                "join_key": cohort.JoinKeyRecord.from_payload(row["join_key"]),
                "measurement": cohort.Measurement.from_payload(row["measurement"]),
            })) for row in raw["rows"]),
        }))

    inputs = {key: series(document[key]) for key in keys}
    result = cohort.compare_sources_tradeoff(
        inputs["primary_candidate"], inputs["secondary_candidate"],
        primary_baseline=inputs["primary_baseline"], secondary_baseline=inputs["secondary_baseline"],
    )
    payload = result.to_view_payload()
    payload["revision_sha256"] = result.revision_sha256
    payload["incomparable_code"] = result.incomparable_code
    payload["evaluator"] = {"id": result.evaluator_id, "sha256": result.evaluator_sha256}
    for row, case in zip(payload["rows"], result.rows, strict=True):
        row["left_delta"] = case.left_delta
        row["right_delta"] = case.right_delta
        row["left_record_id"] = case.left_record_id
        row["right_record_id"] = case.right_record_id
    payload["inputs"] = {
        key: {"source_id": value.source_id, "revision_sha256": value.source_revision_sha256,
              "evaluator_conditions": dict(value.evaluator_conditions)} for key, value in inputs.items()
    }
    if columns is not None:
        if not 32 <= columns <= 240:
            raise ValueError("Display width must be between 32 and 240")
        payload["lines"] = [line.text for line in render_cross_source_lines(payload, columns)]
    return payload


def build(path: Path, expected: str, baseline: int, candidate: int):
    data = _read_pinned(path, expected)
    if data["schema"] != _SCHEMA or data["dataset"]["dataset"] != "https://huggingface.co/datasets/PolyAI/banking77":
        raise ValueError("Expected the retained Banking77 callback format")
    left, right = _callback_rows(data["receipts"], baseline, candidate)
    roster = tuple(data["splits"][_SPLIT])
    if len(roster) > LIMITS.freeze_case_ids_max:
        raise ValueError("Recorded validation population exceeds the selection limit")
    population = {str(i): cohort.JoinKeyRecord(case, 0) for i, case in enumerate(roster)}
    evaluator = {
        "dataset": data["dataset"], "upstream": data["upstream"],
        "evaluator": data["recording"]["evaluator"], "roster": roster,
    }
    definition = cohort.AggregationDefinition(
        "paired_mean_delta", "classification_score", "score", evaluator["evaluator"],
        cohort.canonical_digest(evaluator), _SPLIT,
        (("baseline", cohort.canonical_digest(left)), ("candidate", cohort.canonical_digest(right)),
         ("producer", expected)),
        (("baseline_candidate", baseline), ("candidate", candidate), ("gain_threshold", 0)),
    )
    aggregate = cohort.build_aggregate_cohort(
        definition, cohort.JoinKeySpec("dataset_case_id", "replicate_index"),
        tuple(_score_rows(left, right, population)), expected_population=tuple(population.values()),
    )
    return aggregate, right["cursor"]


def run(client, args: dict[str, Any]) -> dict[str, Any]:
    verb, path = args["selection_verb"], args.get("file")
    if verb == "compare-contributors":
        return _tradeoff(path, args["sha256"], args["columns"])
    if verb == "open-finding":
        finding = cohort.load_frozen_finding(path)
        view = cohort.reopen_with_viewer_state(finding, cohort.ViewerLocalState(
            args["viewer_id"], sort_direction="descending" if args["descending"] else "ascending",
            focus_key=args["focus"], draft_text=args["draft"], panel_placement=args["placement"],
        ))
        view["ordered_contributors"] = [row.to_payload() for row in view["ordered_contributors"]]
        return {"finding": finding.to_payload(), "viewer_local": view}

    if verb != "contributors" and client.viewer is not None:
        raise ValueError("Only the run owner may retain or correct a finding")
    aggregate, cursor = build(args["callbacks"], args["sha256"], args["baseline"], args["candidate"])
    if verb == "correct-finding":
        frozen = cohort.load_frozen_finding(path)
        if (
            frozen.selection.run_id != client.run
            or frozen.definition.evaluator_sha256 != aggregate.definition.evaluator_sha256
            or frozen.definition.parameters != aggregate.definition.parameters
        ):
            raise ValueError("Correction must retain the run, evaluator, roster and candidate pair")
        replay = cohort.replay_source_correction(frozen, aggregate, correction_reason=args["reason"])
        revised = replay.revised_finding
        selection = replace(revised.selection, source_revision_sha256=args["sha256"],
                            time_anchor=cohort.TimeAnchor.pinned(cursor))
        revised = cohort.FrozenFinding.create(
            finding_id=revised.finding_id, title=revised.title, created_by=revised.created_by,
            selection=selection, definition=revised.definition, join_key_spec=revised.join_key_spec,
            denominators=revised.denominators, contributors=revised.contributors,
            missing_members=revised.missing_members, parent_revision_sha256=frozen.revision_sha256,
        )
        if args["out"].resolve() == args["callbacks"].resolve():
            raise ValueError("Finding destination must differ from its producer source")
        cohort.save_frozen_finding(args["out"], revised)
        return {
            "finding": revised.to_payload(),
            "role_flipped": [asdict(delta) for delta in replay.role_flipped],
            "removed_keys": [key.to_payload() for key in replay.removed_keys],
        }

    role = cohort.ContributorRole(args["role"]) if args["role"] else None
    if verb == "freeze-finding":
        rows = aggregate.expand_role(role) if role else aggregate.contributors
        selection = cohort.CohortSelection(
            "banking77", client.run, f"c{args['baseline']}-c{args['candidate']}",
            aggregate.join_key_spec, tuple(row.join_key for row in rows),
            args["sha256"], cohort.TimeAnchor.pinned(cursor),
        )
        finding = aggregate.freeze(
            selection.cohort_id, selection, title="Banking77 validation contributors",
            created_by="owner", subset_role=role,
        )
        if path.resolve() == args["callbacks"].resolve():
            raise ValueError("Finding destination must differ from its producer source")
        cohort.save_frozen_finding(path, finding)
        return finding.to_payload()

    kwargs = {"cursor": args["cursor"], "page_size": args["page_size"]}
    page = (
        aggregate.counterexamples(**kwargs) if role is cohort.ContributorRole.COUNTEREXAMPLE
        else aggregate.page(**kwargs, role=role)
    )
    return {
        "definition": aggregate.definition.to_payload(), "join_key_spec": aggregate.join_key_spec.to_payload(),
        "denominators": aggregate.denominators.to_payload(),
        "missing_members": [key.to_payload() for key in aggregate.missing_members],
        "measured_zeros": {"baseline": aggregate.measured_zeros_baseline,
                           "candidate": aggregate.measured_zeros_candidate},
        "mean_delta": aggregate.mean_delta, "source_cursor": cursor,
        "aggregate_revision_sha256": page.aggregate_revision_sha256, "next_cursor": page.next_cursor,
        "total_matching": page.total_matching, "items": [row.to_payload() for row in page.items],
    }
