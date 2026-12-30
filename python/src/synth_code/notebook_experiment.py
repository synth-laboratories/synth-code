"""Offline experimental notebook actions (SUB-877 through SUB-879)."""

from __future__ import annotations

import difflib
import hashlib
import json
import math
import os
import re
import sqlite3
import stat
import sys
import time
from contextlib import closing, contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any
from uuid import uuid4

from . import notebook_experiment_compare as cmp_mod
from . import notebook_experiment_dag as dag_mod
from . import notebook_experiment_outputs as outputs_mod
from . import notebook_experiment_reactive as reactive_mod
from . import notebook_experiment_widgets as widget_mod
from . import notebook_ipynb as ipynb_mod
from . import notebook_project as nb_project
from . import notebook_review as review
from .limits import LIMITS
from .notebook_authorship import PERSON, Authoring
from .notebook_cell_outputs import OUTPUT_BOUNDS
from .notebook_evidence import EvidenceStore, decision_relation
from .notebook_limited import cut_text
from .notebook_outline import OutlineEditor, block_metadata, today_title
from .notebook_paired import paired_change, paired_delta
from .notebook_policy import ExecutionRequest, OwnerGrant, Permission, Tool, changed_inputs, pin_input
from .notebook_policy_run import DispatchJournal, RunOutcome, RunState
from .notebook_project import NotebookProject, _open_root
from .notebook_python_env import (
    PythonEnvironment,
    RecordedEnvironment,
    cell_seconds,
    selected_python_env,
)
from .notebook_python_prepare import preparation_state

__all__ = ["ExperimentError", "handle", "is_comparison", "selected_pair"]

_MAX_ROWS = LIMITS.notebook_experiment_max_rows
_ACTION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}")
_FIGURE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,120}\.pdf")


class ExperimentError(ValueError):
    """An experiment action is unavailable or its reviewed inputs changed."""


def handle(project: NotebookProject, owner: Path, action: str, params: dict) -> dict:
    """Handle explicit owner commands. Preview and selection operations execute no cell."""
    store = EvidenceStore(project)
    if action == "compare":
        return _compare(store, params["source_path"])
    if action in {"parameters_preview", "parameters_apply"}:
        return _parameters(project, store.project_id, action, params)
    if action.startswith(("dag_", "ipynb_")):
        return (dag_mod if action.startswith("dag_") else ipynb_mod).handle(project, owner, action, params)
    if action in {"compare_runs", "compare_pin_preview", "compare_pin", "reactive_plan", "reactive_run_preview"}:
        mod = reactive_mod if action.startswith("reactive_") else cmp_mod
        return mod.handle(project, owner, action, params)
    if action.startswith("output_"):
        return outputs_mod.handle(project, owner, action, params)
    if action in {"decision_preview", "decide"}:
        comparison = _compare(store, params["source_path"])
        if params.get("source_digest", comparison["source_digest"]) != comparison["source_digest"]:
            raise ExperimentError("saved comparison changed")
        pair = selected_pair(comparison, params.get("pair"))
        if params["decision"] not in {"keep", "reject", "inconclusive", "failed_attempt"}:
            raise ExperimentError("unknown research decision")
        if params["decision"] == "keep" and (
            comparison["comparison_status"] != "paired" or comparison["mean_delta"] <= 0
        ):
            raise ExperimentError("no supported paired improvement")
        rationale = _text(params["rationale"])
        author = _text(params["author"])
        basis = {
            "project_id": store.project_id,
            "project_revision": project.read().revision,
            "source_path": params["source_path"],
            "source_digest": comparison["source_digest"],
            "block_id": params["block_id"],
            "decision": params["decision"],
            "relation": decision_relation(params["decision"]),
            "rationale": rationale,
            "author": author,
        }
        if pair is not None:
            basis["pair"] = pair
        digest = _hash(_json(basis))
        if action == "decision_preview":
            return {"approval_digest": digest, "comparison": comparison, "decision": basis}
        _approved(params, digest)
        pin = store.promote(
            basis["block_id"],
            source_path=basis["source_path"],
            locator="pair:" + str(pair["seed"]) if pair else comparison["trial_id"],
            author=author,
            method="saved Craftax paired comparison",
            outcome=rationale,
            kind="experiment",
            relation=basis["relation"],
            run_id=comparison["run_id"],
            trial_id=(
                (pair.get("candidate") or {}).get("trial_id", comparison["trial_id"])
                if pair
                else comparison["trial_id"]
            ),
            empirical_grade="paired" if comparison["comparison_status"] == "paired" else "untested",
            decision=params["decision"],
            expected_source_digest=basis["source_digest"],
            expected_project_revision=basis["project_revision"],
        )
        return {"evidence": asdict(pin), "comparison": comparison}
    if action == "comparison_status":
        pin = _pin(store, params["revision"])
        retained = store.reopen(pin.revision)
        return {
            "evidence": asdict(pin),
            "status": str(store.status(pin)),
            "comparison": None if retained is None else _parse_comparison(retained),
        }
    journal = DispatchJournal(owner, project_root=project.root)
    with _experiment_store(owner, action) as connection:
        if action == "cell_progress":
            if set(params) != {"action_id", "approval_digest"}:
                raise ExperimentError("invalid run observation")
            action_id = _action(params["action_id"])
            row = connection.execute(
                "SELECT approval_digest, metadata FROM runs WHERE project=? AND action=?",
                (store.project_id, action_id),
            ).fetchone()
            if row is None:
                raise ExperimentError("unknown cell action")
            _approved(params, row["approval_digest"])
            observation = journal.progress(store.project_id, action_id)
            if observation is None:
                raise ExperimentError("cell reservation pending")
            if observation["execution_digest"] != json.loads(row["metadata"])["execution_digest"]:
                raise ExperimentError("run identity changed")
            return {"action_id": action_id, "reviewed_digest": row["approval_digest"], **observation}
        if action == "cell_history":
            rows = connection.execute(
                "SELECT action FROM runs WHERE project=? ORDER BY rowid DESC LIMIT 100", (store.project_id,)
            ).fetchall()
            return {
                "action_ids": [
                    r["action"] for r in rows
                    if journal.inspect(store.project_id, r["action"]) is not None
                ]
            }
        if action in {"cell_preview", "cell_run"}:
            environment = cell_environment(project, owner)
            request, metadata, digest = _request(project, params, environment)
            if action == "cell_preview":
                return {
                    "approval_digest": digest, "request": metadata,
                    "preparation": str(preparation_state(owner, environment)),
                    "output_files": {
                        "entries_max": OUTPUT_BOUNDS.entries_max, "bytes_max": OUTPUT_BOUNDS.bytes_max,
                    },
                }
            _approved(params, digest)
            with _write_tx(connection):
                connection.execute(
                    "INSERT OR IGNORE INTO runs VALUES (?, ?, ?, ?, NULL)",
                    (request.project_id, request.action_id, digest, _json(metadata)),
                )
            saved = _saved(connection, request.project_id, request.action_id)
            if saved["approval_digest"] != digest:
                raise ExperimentError("action already reviewed with another revision")
            prior = journal.inspect(request.project_id, request.action_id)
            start = time.monotonic()
            dispatched_ms = time.time_ns() // 1_000_000
            grant = OwnerGrant(
                request.digest, project.root, frozenset({Permission.READ, Permission.EXECUTE})
            )
            current = project.read()
            outcome = journal.dispatch(
                request, grant,
                current_project_id=current.project_id,
                current_revision=current.revision,
            )
            if prior is None:
                received_ms = time.time_ns() // 1_000_000
                with _write_tx(connection):
                    if outcome.state != RunState.IN_DOUBT:
                        connection.execute(
                            "INSERT OR IGNORE INTO run_observations VALUES (?, ?, ?, ?, ?)",
                            (request.project_id, request.action_id, request.digest, dispatched_ms, received_ms),
                        )
                    connection.execute(
                        "UPDATE runs SET elapsed=? WHERE project=? AND action=? AND elapsed IS NULL",
                        (time.monotonic() - start, request.project_id, request.action_id),
                    )
            return _report(project, connection, outcome)
        if action in {"cell_status", "cell_cancel"}:
            if action == "cell_cancel" and "approval_digest" in params:
                held = _saved(connection, store.project_id, _action(params["action_id"]))
                _approved(params, held["approval_digest"])
            outcome = (journal.cancel if action == "cell_cancel" else journal.inspect)(
                store.project_id, _action(params["action_id"])
            )
            if outcome is None:
                raise ExperimentError("unknown cell action")
            return _report(project, connection, outcome)
        if action in {
            "plot_select", "plot_question_preview", "plot_question", "figure_preview", "figure_pin",
        }:
            outcome = journal.inspect(store.project_id, _action(params["action_id"]))
            if outcome is None or outcome.state != RunState.SUCCEEDED:
                raise ExperimentError("successful cell required")
            report = _report(project, connection, outcome)
            selection = _selection(report, params)
            if action == "plot_select":
                return selection
            if report["stale"]:
                raise ExperimentError("cell inputs changed; review a fresh run")
            if action in {"plot_question_preview", "plot_question"}:
                return _plot_question(project, action, params, selection)
            caption = _text(params["caption"])
            author = _text(params["author"])
            name = params["figure_path"]
            if not isinstance(name, str) or not _FIGURE_NAME.fullmatch(name):
                raise ExperimentError("figure path must be a new project-root PDF filename")
            basis = {
                "project_id": store.project_id,
                "project_revision": project.read().revision,
                "block_id": params["block_id"], "caption": caption, "author": author,
                "figure_path": name, "selection": selection,
            }
            pdf = _pdf(selection["rows"], caption)
            digest = _hash(_json({**basis, "pdf_digest": _hash(pdf)}))
            if action == "figure_preview":
                return {"approval_digest": digest, "figure_digest": _hash(pdf), "selection": selection}
            _approved(params, digest)
            recorded = RecordedEnvironment.from_metadata(report["request"]["environment"])
            # Validate the block before creating the figure. Publication is still a separate action.
            if basis["block_id"] not in project.rebuild_index():
                raise ExperimentError("unknown figure anchor")
            try:
                _publish_new(project.root, name, pdf)
            except FileExistsError as exc:
                raise ExperimentError("figure already exists; choose a new revision filename") from exc
            pin = store.promote(
                basis["block_id"],
                source_path=name,
                locator=f"cell:{outcome.action_id}",
                author=author,
                method=outputs_mod.FIGURE_METHOD,
                outcome=_json(
                    {
                        "caption": caption,
                        "format": "synth.figure.v1",
                        "run": {
                            "action_id": outcome.action_id,
                            "execution_digest": report["request"]["execution_digest"],
                            "code_path": report["request"]["code_path"],
                            "parameters_path": report["request"]["parameters_path"],
                            "inputs": report["request"]["inputs"],
                            "python": recorded.python,
                            **({} if recorded.digest is None else {"environment_digest": recorded.digest}),
                        },
                        "output_digest": report["output_digest"],
                        "selection": {key: selection[key] for key in ("x_min", "x_max", "rows")},
                        "figure_digest": _hash(pdf),
                    }
                ).decode(),
                kind="experiment",
                inputs=tuple(pin["relative_path"] for pin in report["request"]["inputs"]),
                review="owner reviewed",
                run_id=outcome.action_id,
                expected_source_digest=_hash(pdf),
                expected_project_revision=basis["project_revision"],
                expected_inputs=tuple(
                    (pin["relative_path"], pin["sha256"]) for pin in report["request"]["inputs"]
                ),
            )
            return {
                "figure_path": name,
                "figure_digest": _hash(pdf),
                "evidence": asdict(pin),
                "selection": selection,
            }
    raise ExperimentError("unknown experiment action")


def selected_pair(comparison: dict, key: str | None) -> dict | None:
    if key is None:
        return None
    matches = [row for row in comparison.get("rows", []) if str(row["seed"]) == key]
    if len(matches) != 1:
        raise ExperimentError("unknown trial or ambiguous seed")
    return matches[0]


def _compare(store: EvidenceStore, path: str) -> dict:
    return _parse_comparison(store._source(path))


def is_comparison(data: bytes) -> bool:
    """Route only recognized retained results to the comparison inspector."""
    if b"synth.craftax-" not in data and b"held_out" not in data:
        return False
    try:
        _parse_comparison(data)
    except ExperimentError:
        return False
    return True


def _distinct_fields(fields: list[tuple[str, Any]]) -> dict:
    # Two declarations of the same population or score must never resolve by file order.
    result = dict(fields)
    if len(result) != len(fields):
        raise ExperimentError("duplicate saved comparison field")
    return result


def _expected_seeds(raw: dict) -> set[int] | None:
    if raw["schema"] == "synth.craftax-comparison.v1":
        if "expected_seeds" in raw:
            raise ExperimentError("declared seeds require a version 2 comparison")
        return None
    if raw["schema"] != "synth.craftax-comparison.v2":
        raise ExperimentError("unsupported saved comparison")
    seeds = raw.get("expected_seeds")
    if (not isinstance(seeds, list) or not 0 < len(seeds) <= LIMITS.notebook_experiment_compare_max_trials
            or any(type(seed) is not int for seed in seeds) or len(set(seeds)) != len(seeds)):
        raise ExperimentError("invalid expected seeds")
    return set(seeds)


def _parse_comparison(data: bytes) -> dict:
    try:
        raw = json.loads(data, object_pairs_hook=_distinct_fields)
        if isinstance(raw, dict) and raw.get("schema") == "synth.craftax-retained-pairs.v1":
            from .notebook_craftax import compare_retained

            return {**compare_retained(raw, data.decode()), "source_digest": _hash(data)}
        if isinstance(raw, dict) and "schema" not in raw and "held_out" in raw:
            return _retained_summary(data, raw)
        expected = _expected_seeds(raw)
        for key in (
            "run_id",
            "trial_id",
            "objective",
            "policy_revision",
            "evaluator_revision",
            "protocol",
        ):
            _text(raw[key])
        if "baseline_policy_revision" in raw:
            _text(raw["baseline_policy_revision"])
        baseline, candidate = raw["baseline"], raw["candidate"]
        left, right = _observations(baseline, expected), _observations(candidate, expected)
        compatible = (
            baseline["slice"] == candidate["slice"]
            and baseline["protocol"] == candidate["protocol"] == raw["protocol"]
            and set(left) == set(right)
        )
        seeds = sorted(set(left) | set(right))
        rows = []
        differences = []
        for seed in seeds:
            a, b = left.get(seed), right.get(seed)
            delta = (
                paired_delta(b["score"], a["score"])
                if a and b and a["score"] is not None and b["score"] is not None
                else None
            )
            rows.append(
                {
                    "seed": seed,
                    "baseline": a,
                    "candidate": b,
                    "delta": delta if compatible else None,
                }
            )
            if delta is not None:
                differences.append(delta)
        complete = compatible and len(differences) == len(seeds) and bool(seeds)
        change = paired_change(differences) if complete else None
        return {
            "source_digest": _hash(data),
            "run_id": raw["run_id"],
            "trial_id": raw["trial_id"],
            "objective": raw["objective"],
            "policy_revision": raw["policy_revision"],
            "baseline_policy_revision": raw.get("baseline_policy_revision"),
            "evaluator_revision": raw["evaluator_revision"],
            "protocol": raw["protocol"],
            "slice": baseline["slice"] if compatible else None,
            "budget": raw["budget"],
            "elapsed_seconds": _recorded_elapsed(raw.get("elapsed_seconds")),
            "cost": raw.get("cost"),
            "comparison_status": "paired" if complete else "inconclusive",
            "mean_delta": change.mean if change else None,
            "standard_error": change.standard_error if change else None,
            "paired_interval": change.interval() if change else None,
            "denominator": len(seeds),
            "complete_pairs": len(differences) if compatible else 0,
            "rows": rows,
        }
    except (TypeError, KeyError, ValueError, ArithmeticError, RecursionError) as exc:
        raise ExperimentError("invalid saved Craftax comparison") from exc


def _recorded_elapsed(value: Any) -> float | None:
    if value is not None and (not _number(value) or value < 0):
        raise ExperimentError("invalid recorded elapsed time")
    return value


def _retained_summary(data: bytes, raw: dict) -> dict:
    """Read the retained R1 outcome format, keeping its reported aggregate distinct."""
    held_out = raw["held_out"]
    for key in ("selected_policy", "seed_policy", "native_result_sha256", "native_summary_sha256"):
        digest = _text(raw[key]).removeprefix("sha256:")
        if not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise ExperimentError("invalid retained summary digest")
    pairs = held_out["pairs"]
    if type(pairs) is not int or pairs <= 0:
        raise ExperimentError("invalid reported pair count")
    for key in ("mean_delta", "ci_low", "ci_high"):
        if not _number(held_out[key]):
            raise ExperimentError("invalid reported held-out statistic")
    return {
        "source_digest": _hash(data),
        "run_id": _text(raw["run_id"]),
        "trial_id": raw["selected_policy"],
        "objective": None,
        "policy_revision": raw["selected_policy"],
        "baseline_policy_revision": raw["seed_policy"],
        "evaluator_revision": None,
        "protocol": _text(held_out["ci_method"]),
        "slice": "held-out",
        "budget": {"rollouts_completed": raw["rollouts_completed"]},
        "elapsed_seconds": None,
        "cost": {"micros": raw["spend_micros"], "currency": "USD"},
        "comparison_status": "reported_summary",
        "mean_delta": None,
        "standard_error": None,
        "denominator": pairs,
        "complete_pairs": 0,
        "rows": [],
        "reported_held_out": held_out,
        "reported_development_score": raw["selected_dev"],
        "native_result_sha256": raw["native_result_sha256"],
        "native_summary_sha256": raw["native_summary_sha256"],
        "cursor": raw["cursor"],
        "notice": "Raw paired observations unavailable in retained summary",
    }


def _observations(arm: dict, expected: set[int] | None) -> dict:
    _text(arm["slice"])
    observations = arm["observations"]
    if (not isinstance(observations, list) or len(observations) > LIMITS.notebook_experiment_compare_max_trials
            or (not observations and expected is None)):
        raise ExperimentError("invalid comparison rows")
    result = {}
    for row in observations:
        seed, score, status = row["seed"], row["score"], row["status"]
        if type(seed) is not int or seed in result:
            raise ExperimentError("duplicate or invalid seed")
        if expected is not None and seed not in expected:
            raise ExperimentError("unexpected world in saved comparison")
        if score is not None and not _number(score):
            raise ExperimentError("invalid score")
        if (status == "ok") != (score is not None) or status not in {"ok", "failed", "missing"}:
            raise ExperimentError("invalid observation outcome")
        result[seed] = {"score": score, "status": status}
    if expected is not None:
        # Preserve a missing world even when neither condition returned a row.
        for seed in expected - result.keys():
            result[seed] = {"score": None, "status": "missing"}
    return result


def cell_environment(project: NotebookProject, owner: Path) -> PythonEnvironment | None:
    """The owner's selected environment, or ``None`` for the bundled interpreter."""
    return selected_python_env(owner, forbidden_roots=(project.root, project.notebook_root))


def _request(
    project: NotebookProject, params: dict, environment: PythonEnvironment | None
) -> tuple[ExecutionRequest, dict, str]:
    snapshot = project.read()
    paths = params.get("inputs", [])
    if not isinstance(paths, list) or len(paths) > 60:
        raise ExperimentError("invalid cell inputs")
    code, parameters_path = params["code_path"], params.get("parameters_path")
    paths = tuple(dict.fromkeys([code, *paths, *([parameters_path] if parameters_path else [])]))
    inputs = tuple(pin_input(project.root, path) for path in paths)
    request = ExecutionRequest(
        snapshot.project_id, snapshot.revision, _action(params["action_id"]), Tool.PYTHON, code,
        inputs, ".", cell_seconds(params.get("timeout_seconds"), environment), params.get("output_bytes_max", 65536),
        None if environment is None else environment.digest,
    )
    parameter_values = None
    if parameters_path is not None:
        parameter_data = EvidenceStore(project)._source(parameters_path)
        parameter_pin = next(pin for pin in inputs if pin.relative_path == parameters_path)
        if _hash(parameter_data) != parameter_pin.sha256 or len(parameter_data) > 8192:
            raise ExperimentError("parameters changed or exceed limit")
        try:
            parameter_values = json.loads(parameter_data)
        except ValueError as exc:
            raise ExperimentError("parameters must be JSON") from exc
        if not isinstance(parameter_values, dict):
            raise ExperimentError("parameters must be a JSON object")
    meta = {
        "project_id": request.project_id, "revision": request.revision, "action_id": request.action_id,
        "code_path": code, "inputs": [asdict(pin) for pin in inputs],
        "parameters_path": parameters_path, "parameters": parameter_values,
        "timeout_seconds": request.timeout_seconds, "output_bytes_max": request.output_bytes_max,
        "execution_digest": request.digest,
        "environment": (
            {"python": sys.version, "executable": str(Path(sys.executable).resolve())}
            if environment is None
            else environment.to_metadata()
        ),
    }
    return request, meta, _hash(_json(meta))


@contextmanager
def _write_tx(connection: sqlite3.Connection):
    connection.execute("BEGIN IMMEDIATE")
    try:
        yield connection
        connection.commit()
    except BaseException:
        if connection.in_transaction:
            connection.rollback()
        raise


def _checkpoint(database: Path) -> os.stat_result:
    info = database.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
        raise ExperimentError("unsafe experiment journal")
    for suffix in ("-wal", "-shm", "-journal"):
        try:
            os.lstat(str(database) + suffix)
        except FileNotFoundError:
            continue
        raise ExperimentError("experiment journal is active")
    return info


@contextmanager
def _experiment_store(owner: Path, action: str):
    try:
        connection = _connect(owner)
    except sqlite3.OperationalError as error:
        # A sandboxed view may read the checkpoint but cannot create WAL
        # sidecars. Never ignore an active WAL or grant the view write access.
        if action != "cell_status" or error.sqlite_errorcode & 0xff != sqlite3.SQLITE_CANTOPEN:
            raise
        database = owner / "experiments.sqlite"
        before = _checkpoint(database)
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro&immutable=1", uri=True)) as snapshot:
            snapshot.row_factory = sqlite3.Row
            yield snapshot
        after = _checkpoint(database)
        if not os.path.samestat(before, after) or before.st_ctime_ns != after.st_ctime_ns or before.st_size != after.st_size:
            raise ExperimentError("experiment journal changed")
    else:
        with closing(connection):
            yield connection


def _connect(owner: Path) -> sqlite3.Connection:
    database = owner / "experiments.sqlite"
    if database.exists() or database.is_symlink():
        m = database.lstat()
        if not stat.S_ISREG(m.st_mode) or m.st_nlink != 1 or m.st_uid != os.getuid():
            raise ExperimentError("unsafe experiment journal")
    connection = sqlite3.connect(
        database, timeout=LIMITS.notebook_database_wait_seconds, isolation_level=None
    )
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=5000")
        if connection.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
            connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA synchronous=FULL")
        connection.execute("PRAGMA foreign_keys=ON")
        if connection.execute(
            "SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN ('runs','run_observations')"
        ).fetchone()[0] != 2:
            with _write_tx(connection):
                connection.execute("""CREATE TABLE IF NOT EXISTS runs (
                    project TEXT NOT NULL, action TEXT NOT NULL, approval_digest TEXT NOT NULL,
                    metadata BLOB NOT NULL, elapsed REAL, PRIMARY KEY(project,action))""")
                # Keep the original five-column runs layout and its digests intact.
                connection.execute("""CREATE TABLE IF NOT EXISTS run_observations (
                    project TEXT NOT NULL, action TEXT NOT NULL, execution_digest TEXT NOT NULL,
                    dispatched_ms INTEGER NOT NULL, received_ms INTEGER NOT NULL,
                    PRIMARY KEY(project,action))""")
    except BaseException:
        connection.close()
        raise
    return connection


def _saved(connection, project_id: str, action_id: str):
    row = connection.execute(
        "SELECT * FROM runs WHERE project=? AND action=?", (project_id, action_id)
    ).fetchone()
    if row is None:
        raise ExperimentError("unknown experiment run")
    return row


def _report(project: NotebookProject, connection, outcome: RunOutcome) -> dict:
    row = _saved(connection, outcome.project_id, outcome.action_id)
    request = json.loads(row["metadata"])
    project_changed = project.read().revision != request["revision"]
    # A subsequent note, decision or link does not change a closed set of pinned inputs.
    stale = bool(changed_inputs(project.root, request["inputs"]))
    stdout = outcome.output.decode("utf-8", errors="replace")
    return {
        "action_id": outcome.action_id, "status": str(outcome.state),
        "cancel_requested": outcome.cancel_requested, "reviewed_digest": row["approval_digest"],
        "return_code": outcome.return_code, "diagnostics": outcome.detail,
        "failure": None if outcome.failure is None else asdict(outcome.failure),
        "stdout": stdout, "output_digest": _hash(outcome.output),
        "elapsed_seconds": row["elapsed"], "request": request,
        "seed": widget_mod.declared_seed(request["parameters"]).to_dict(),
        "stale": stale, "project_changed": project_changed,
        "rows": _table(stdout) if outcome.state == RunState.SUCCEEDED else [],
        "output_files": [asdict(file) for file in outcome.outputs.files],
        "refused_outputs": [asdict(entry) for entry in outcome.outputs.refused],
    }


def _table(stdout: str) -> list[dict]:
    try:
        rows = json.loads(stdout)["rows"]
        if not isinstance(rows, list) or len(rows) > _MAX_ROWS:
            return []
        seen = set()
        for row in rows:
            identifier = _action(row["id"])
            if identifier in seen or not _number(row["x"]) or not _number(row["y"]):
                return []
            seen.add(identifier)
        # Discard arbitrary cell metadata: selected rows carry exact numeric coordinates and IDs.
        return [{"id": row["id"], "x": row["x"], "y": row["y"]} for row in rows]
    except (ValueError, TypeError, KeyError, RecursionError):
        return []


def _selection(report: dict, params: dict) -> dict:
    if params.get("output_digest", report["output_digest"]) != report["output_digest"]:
        raise ExperimentError("plot output changed")
    identifiers = params["row_ids"]
    if not isinstance(identifiers, list) or not identifiers or len(identifiers) > _MAX_ROWS:
        raise ExperimentError("invalid row selection")
    if not all(isinstance(identifier, str) for identifier in identifiers):
        raise ExperimentError("invalid row identity")
    if len(set(identifiers)) != len(identifiers):
        raise ExperimentError("duplicate selection")
    rows = {row["id"]: row for row in report["rows"]}
    if any(identifier not in rows for identifier in identifiers):
        raise ExperimentError("unknown selection row")
    lower, upper = params.get("x_min"), params.get("x_max")
    if lower is not None and not _number(lower) or upper is not None and not _number(upper):
        raise ExperimentError("invalid filter")
    points = [rows[identifier] for identifier in identifiers]
    if any((lower is not None and r["x"] < lower) or (upper is not None and r["x"] > upper) for r in points):
        raise ExperimentError("selection outside filter")
    return {
        "action_id": report["action_id"], "output_digest": report["output_digest"],
        "request": report["request"], "x_min": lower, "x_max": upper,
        "rows": points, "stale": report["stale"],
    }


def _plot_question(project: NotebookProject, action: str, params: dict, selection: dict) -> dict:
    editor, text, title = OutlineEditor(project, authoring=Authoring(PERSON)), _text(params["question"]), today_title()
    link = {
        "action_id": selection["action_id"], "output_digest": selection["output_digest"],
        "row_ids": [p["id"] for p in selection["rows"]],
        "x_min": selection["x_min"], "x_max": selection["x_max"],
    }
    # Keep interpreter paths, local approval material and raw logs out of shared notes.
    if len(_json(link)) > 64000:
        raise ExperimentError("plot selection too large for a question")
    basis = {
        "project_id": editor.snapshot.project_id, "project_revision": editor.snapshot.revision,
        "page": title, "question": text, "plot_selection": link,
    }
    digest = _hash(_json(basis))
    if action == "plot_question_preview":
        return {**basis, "approval_digest": digest}
    # A lost acknowledgement must not add the block again or replay execution.
    identity = "plot-" + str(params.get("approval_digest"))
    for page in editor.snapshot.pages:
        for block in page.blocks:
            if block.id == identity:
                if block.text != text or block_metadata(block).get("plot_selection") != link:
                    raise ExperimentError("question changed after approval")
                return {"page_id": page.id, "block_id": block.id, "created": False}
    _approved(params, digest)
    page_id, block_id = editor.capture_plot_question(title=title, identity=identity, text=text, selection=link)
    return {"page_id": page_id, "block_id": block_id, "created": True}


def _pdf(rows: list[dict], caption: str) -> bytes:
    # Render a bounded scatter plot using PDF vector graphics, with numeric axis labels.
    xs, ys = [row["x"] for row in rows], [row["y"] for row in rows]
    min_x, max_x, min_y, max_y = min(xs), max(xs), min(ys), max(ys)
    x_span, y_span = max_x - min_x or 1, max_y - min_y or 1
    commands = [
        "0.8 w 35 45 m 35 220 l 365 220 l S", "35 45 m 365 45 l S",
        "BT /F1 10 Tf 35 235 Td (" + _pdf_text(cut_text(caption, LIMITS.notebook_figure_caption_chars)) + ") Tj ET",
        *(f"0.15 0.35 0.65 rg {35 + 320 * (r['x'] - min_x) / x_span:.3f} {45 + 170 * (r['y'] - min_y) / y_span:.3f} 4 4 re f" for r in rows),
        *(f"0 g BT /F1 8 Tf {x} {y} Td ({lbl:.4g}) Tj ET" for x, y, lbl in [(35, 30, min_x), (330, 30, max_x), (5, 45, min_y), (5, 218, max_y)]),
    ]
    stream = "\n".join(commands).encode("ascii")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 400 260] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream",
    ]
    pdf, offsets = bytearray(b"%PDF-1.4\n"), []
    for index, item in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf.extend(f"{index} 0 obj\n".encode() + item + b"\nendobj\n")
    xref = len(pdf)
    pdf.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    pdf.extend(b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets))
    pdf.extend(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return bytes(pdf)


def _pdf_text(text: str) -> str:
    clean = text.replace("…", "...").encode("ascii", errors="replace").decode().replace("\\", "\\\\")
    return clean.replace("(", "\\(").replace(")", "\\)").replace("\n", " ").replace("\r", " ")


def _publish_new(root: Path, name: str, data: bytes) -> None:
    """Publish a complete new file. Raises ``FileExistsError`` rather than replace one."""
    with _open_root(root) as directory:
        temporary = f".figure-{uuid4().hex}.tmp"
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
        finally:
            os.unlink(temporary, dir_fd=directory)
            os.fsync(directory)


_PARAM_BYTES_MAX, _PARAM_KEYS_MAX, _PARAM_STR_MAX, _COMPARE_RUNS_MAX = 8192, 64, 512, 16
_SHA256 = re.compile(r"[a-f0-9]{64}")


def _param_parts(path: Any) -> tuple[str, ...]:
    if not isinstance(path, str) or not 1 <= len(path) <= LIMITS.notebook_relative_path_chars_max or any(c in path for c in "\\:\x00") or path.startswith("/"):
        raise ExperimentError("parameters path must be project-relative")
    parts = tuple(path.split("/"))
    if len(parts) > 32 or any(not p or p.startswith(".") for p in parts) or Path(parts[-1]).suffix.lower() != ".json":
        raise ExperimentError("parameters path must be a project-relative JSON file")
    return parts


def _param_type(value: Any) -> str:
    if type(value) is bool:
        return "bool"
    if type(value) is int and -1e12 <= value <= 1e12:
        return "int"
    if type(value) is float and _number(value):
        return "float"
    if type(value) is str and len(value) <= _PARAM_STR_MAX and "\x00" not in value:
        return "str"
    raise ExperimentError("parameters must contain bounded scalar values (bool, int, float, str)")


def _parse_parameters(raw: bytes) -> dict[str, Any]:
    try:
        text = raw.decode("utf-8")
        if "\x00" in text:
            raise ExperimentError("parameters contain null byte")
        data = nb_project._loads_strict_json(text)
    except (UnicodeDecodeError, nb_project.ProjectError, ValueError, RecursionError) as exc:
        raise ExperimentError("parameters must be valid JSON") from exc
    if not isinstance(data, dict) or len(data) > _PARAM_KEYS_MAX:
        raise ExperimentError("parameters must be a bounded JSON object")
    for key, value in data.items():
        if not isinstance(key, str) or not key.strip() or len(key) > 128 or "\x00" in key:
            raise ExperimentError("invalid parameter key")
        _param_type(value)
    return data


def _parameters(project: NotebookProject, project_id: str, action: str, params: dict) -> dict:
    path, expected = params.get("parameters_path"), params.get("expected_sha256")
    parts = _param_parts(path)
    if (action == "parameters_apply" or expected is not None) and (
        not isinstance(expected, str) or not _SHA256.fullmatch(expected)
    ):
        raise ExperimentError("expected_sha256 required")
    try:
        with review._directory(project.root, parts[:-1]) as directory:
            raw, mode = review._read(directory, parts[-1], maximum=_PARAM_BYTES_MAX)
            sha256 = _hash(raw)
            if expected is not None and sha256 != expected:
                raise ExperimentError("parameters changed on disk")
            current, raw_overrides = _parse_parameters(raw), params.get("overrides")
            wspecs = params.get("widget_specs") if "widget_specs" in params else widget_mod.load_widget_specs(project.root, path)
            widgets = widget_mod.parse_parameter_widgets(current, wspecs)
            if raw_overrides is None and action == "parameters_apply":
                raise ExperimentError("overrides required")
            overrides = {} if raw_overrides is None else raw_overrides
            if not isinstance(overrides, dict) or len(overrides) > _PARAM_KEYS_MAX:
                raise ExperimentError("overrides must be a bounded JSON object")
            proposed, changes = dict(current), []
            for key in sorted(overrides):
                if key not in current:
                    raise ExperimentError(f"unknown parameter key: {key}")
                before, after = current[key], overrides[key]
                b_kind, a_kind = _param_type(before), _param_type(after)
                if (b_kind in {"int", "float"}) != (a_kind in {"int", "float"}) or (
                    b_kind not in {"int", "float"} and b_kind != a_kind
                ):
                    raise ExperimentError(f"parameter type mismatch for {key}")
                if type(before) is type(after) and before == after:
                    continue
                proposed[key] = after
                changes.append({"key": key, "type": a_kind, "before": before, "after": after})
            if overrides:
                widget_mod.validate_widget_overrides(widgets, overrides)
            if changes:
                proposed_text = json.dumps(proposed, indent=2, sort_keys=True, allow_nan=False) + "\n"
                proposed_raw = proposed_text.encode("utf-8")
                if len(proposed_raw) > _PARAM_BYTES_MAX:
                    raise ExperimentError("parameters exceed size limit")
                proposed_sha256 = _hash(proposed_raw)
                diff = list(difflib.unified_diff(
                    raw.decode("utf-8").splitlines(), proposed_text.splitlines(),
                    fromfile=f"a/{path}", tofile=f"b/{path}", lineterm="",
                ))
            else:
                proposed_raw, proposed_sha256, diff = raw, sha256, []
            digest = _hash(_json({"project_id": project_id, "parameters_path": path,
                                  "expected_sha256": sha256, "proposed_sha256": proposed_sha256, "changes": changes}))
            if action == "parameters_preview":
                return {
                    "parameters_path": path, "sha256": sha256, "proposed_sha256": proposed_sha256,
                    "parameters": current, "proposed": proposed, "changes": changes,
                    "changed": bool(changes), "diff": diff, "approval_digest": digest,
                    "fields": [{"key": k, "type": _param_type(v), "value": v} for k, v in sorted(current.items())],
                    "widgets": [w.to_dict() for w in widgets],
                }
            if not changes:
                raise ExperimentError("no parameter changes")
            _approved(params, digest)
            review._write(directory, parts[-1], proposed_raw, mode=mode, expected=(raw, mode))
            return {
                "parameters_path": path, "previous_sha256": sha256, "sha256": proposed_sha256,
                "parameters": proposed, "changes": changes,
                "fields": [{"key": k, "type": _param_type(v), "value": v} for k, v in sorted(proposed.items())],
                "widgets": [w.to_dict() for w in widget_mod.parse_parameter_widgets(proposed, wspecs)],
            }
    except (review.ReviewError, widget_mod.WidgetError, OSError) as exc:
        raise ExperimentError(f"parameters file unavailable or changed: {exc}") from exc


def _pin(store: EvidenceStore, revision: str):
    if (item := next((item for item in store.pins() if item.revision == revision), None)) is None:
        raise ExperimentError("unknown evidence revision")
    return item


def _approved(params: dict, digest: str) -> None:
    if params.get("approval_digest") != digest:
        raise ExperimentError("review current approval digest")


def _action(value: Any) -> str:
    if not isinstance(value, str) or not _ACTION_ID.fullmatch(value):
        raise ExperimentError("invalid action or row identity")
    return value


def _text(value: Any) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 4096:
        raise ExperimentError("invalid text")
    return value


def _number(value: Any) -> bool:
    return type(value) in {int, float} and -1e12 <= value <= 1e12 and math.isfinite(value)


def _json(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
