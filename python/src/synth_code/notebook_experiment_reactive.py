"""Reactive parameter/cell impact graph and approval-fenced topological re-run previews."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from contextlib import closing
from enum import StrEnum
from pathlib import Path
from typing import Any
from uuid import uuid4

from . import notebook_experiment_dag as dag_mod
from .limits import LIMITS
from .notebook_policy import TIMEOUT_SECONDS_MAX, _read_input
from .notebook_policy_run import DispatchJournal
from .notebook_project import NotebookProject
from .notebook_python_env import PythonEnvironment, RecordedEnvironment, cell_seconds

__all__ = ("ReactiveError", "ReactiveErrorCode", "build_reactive_plan", "handle", "preview_reactive_run")

_MIN_OUTPUT_BYTES = LIMITS.notebook_experiment_reactive_min_output_bytes
_MAX_OUTPUT_BYTES = LIMITS.notebook_experiment_reactive_max_output_bytes
_MAX_CHANGED_NAMES = LIMITS.notebook_experiment_reactive_max_changed_names


class ReactiveErrorCode(StrEnum):
    INVALID = "invalid_reactive_request"
    CYCLE = "reactive_cycle_refused"
    STALE_PLAN = "reactive_plan_stale"
    LIMIT = "reactive_limit_exceeded"


class ReactiveError(ValueError):
    """Typed refusal for reactive impact planning or approval-fenced re-run previews."""

    def __init__(self, code: ReactiveErrorCode, detail: str, *, cycle: Sequence[str] = ()) -> None:
        self.code = code
        self.detail = detail
        self.cycle = tuple(cycle)
        super().__init__(f"{code}: {detail}")


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _non_empty_opt_str(value: Any, name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise ReactiveError(ReactiveErrorCode.INVALID, f"{name} must be a non-empty string")
    return value


def _string_list(params: Mapping[str, Any], primary: str, alias: str | None = None) -> list[str]:
    raw = params.get(primary)
    if raw is None and alias is not None:
        raw = params.get(alias)
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > _MAX_CHANGED_NAMES:
        raise ReactiveError(ReactiveErrorCode.INVALID, f"{primary} must be a bounded list of strings")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise ReactiveError(ReactiveErrorCode.INVALID, f"{primary} entries must be non-empty strings")
        if item not in out:
            out.append(item)
    return out


def _bounded_int(value: Any, name: str, lo: int, hi: int, default: int) -> int:
    if value is None:
        return default
    if type(value) is not int or not lo <= value <= hi:
        raise ReactiveError(ReactiveErrorCode.LIMIT, f"{name} must be an integer in {lo}..{hi}")
    return value


def _translate_dag_error(exc: dag_mod.DagError) -> ReactiveError:
    if exc.code is dag_mod.DagErrorCode.CYCLE:
        return ReactiveError(ReactiveErrorCode.CYCLE, exc.detail, cycle=exc.cycle)
    if exc.code is dag_mod.DagErrorCode.LIMIT:
        return ReactiveError(ReactiveErrorCode.LIMIT, exc.detail)
    return ReactiveError(ReactiveErrorCode.INVALID, exc.detail)


def _latest_runs_with_seq(
    project: NotebookProject, owner: Path, project_id: str
) -> dict[str, tuple[int, dict[str, Any]]]:
    from . import notebook_experiment as exp

    journal = DispatchJournal(owner, project_root=project.root)
    latest: dict[str, tuple[int, dict[str, Any]]] = {}
    with closing(exp._connect(owner)) as conn:
        rows = conn.execute(
            "SELECT rowid, action FROM runs WHERE project=? ORDER BY rowid DESC LIMIT 200", (project_id,)
        ).fetchall()
        for row in rows:
            outcome = journal.inspect(project_id, row["action"])
            if outcome is None:
                continue
            report = exp._report(project, conn, outcome)
            cpath = report["request"].get("code_path")
            if isinstance(cpath, str) and cpath not in latest:
                latest[cpath] = (int(row["rowid"]), report)
    return latest


def _pairs_digest(pairs: Sequence[tuple[str, str]]) -> str:
    return _sha256(_json_bytes([[k, v] for k, v in sorted(pairs)]))


def _current_file_pairs(
    project: NotebookProject, cell: Mapping[str, Any], source_sha256: str
) -> tuple[list[tuple[str, str]], str | None]:
    cpath = cell.get("code_path")
    if not isinstance(cpath, str) or not cpath:
        return [], None
    pairs: dict[str, str] = {cpath: source_sha256}
    ppath, param_sha = cell.get("parameters_path"), None
    if isinstance(ppath, str) and ppath:
        param_sha = _sha256(_read_input(project.root, ppath))
        pairs[ppath] = param_sha
    for inp in cell.get("inputs") or ():
        if isinstance(inp, str) and inp and inp not in pairs:
            pairs[inp] = _sha256(_read_input(project.root, inp))
    return sorted(pairs.items()), param_sha


def _report_input_map(report: Mapping[str, Any] | None) -> dict[str, str]:
    if not report:
        return {}
    return {
        p["relative_path"]: p["sha256"]
        for p in (report.get("request") or {}).get("inputs") or ()
        if isinstance(p, Mapping) and isinstance(p.get("relative_path"), str) and isinstance(p.get("sha256"), str)
    }


def _resolve_cells(
    project: NotebookProject,
    params: Mapping[str, Any],
    latest: Mapping[str, tuple[int, dict[str, Any]]],
) -> list[dict[str, Any]]:
    fallback_ppath = _non_empty_opt_str(params.get("parameters_path"), "parameters_path")
    extra_inputs = params.get("inputs") or []
    if not isinstance(extra_inputs, list) or not all(isinstance(i, str) and i for i in extra_inputs):
        raise ReactiveError(ReactiveErrorCode.INVALID, "inputs must be a list of file paths")
    param_name = Path(fallback_ppath).name if fallback_ppath else "parameters.json"

    if params.get("cells") is not None:
        raw_cells = params["cells"]
        if not isinstance(raw_cells, list) or not raw_cells:
            raise ReactiveError(ReactiveErrorCode.INVALID, "cells must be a non-empty list")
        resolved: list[dict[str, Any]] = []
        for entry in raw_cells:
            if not isinstance(entry, Mapping):
                raise ReactiveError(ReactiveErrorCode.INVALID, "cell entry must be an object")
            item = dict(entry)
            cpath = item.get("code_path")
            if "source" not in item and isinstance(cpath, str):
                item["source"] = _read_input(project.root, cpath).decode("utf-8")
            if isinstance(cpath, str) and cpath in latest:
                seq, rep = latest[cpath]
                item.setdefault("last_action_id", rep["action_id"])
                item.setdefault("last_status", rep["status"])
                item.setdefault("_run_seq", seq)
                item.setdefault("_report", rep)
            item.setdefault("inputs", list(extra_inputs))
            resolved.append(item)
        return resolved

    code_paths = params.get("code_paths")
    if code_paths is None:
        from . import notebook_files as files

        code_paths = [p for p in files.inventory(project)[0] if p.endswith(".py")]
    if not isinstance(code_paths, list) or not code_paths:
        raise ReactiveError(ReactiveErrorCode.INVALID, "no Python cells found in project")
    resolved = []
    for cpath in code_paths:
        if not isinstance(cpath, str) or not cpath:
            raise ReactiveError(ReactiveErrorCode.INVALID, "code_paths entries must be non-empty strings")
        source = _read_input(project.root, cpath).decode("utf-8")
        seq, rep = latest.get(cpath, (None, None))
        if rep is not None:
            cell_ppath = rep["request"].get("parameters_path")
        elif fallback_ppath:
            try:
                sym = dag_mod.extract_cell_symbols(source, parameters_filename=param_name)
            except dag_mod.DagError as exc:
                raise _translate_dag_error(exc) from exc
            cell_ppath = fallback_ppath if (sym.reads_parameters_file or sym.referenced_params) else None
        else:
            cell_ppath = None
        resolved.append({
            "cell_id": cpath, "title": Path(cpath).stem, "code_path": cpath, "source": source,
            "parameters_path": cell_ppath, "inputs": list(extra_inputs),
            "last_action_id": rep["action_id"] if rep else None,
            "last_status": rep["status"] if rep else None, "_run_seq": seq, "_report": rep,
        })
    return resolved


def build_reactive_plan(project: NotebookProject, owner: Path, params: Mapping[str, Any]) -> dict[str, Any]:
    """Compute exact topological downstream affected cells & clean cells (zero execution)."""
    from . import notebook_experiment as exp

    return _plan(project, owner, params, exp.cell_environment(project, owner))


def _environment_binding(environment: PythonEnvironment | None) -> dict[str, str]:
    """Plan digest fields. The bundled interpreter adds none, so its plans keep their digest."""
    return {} if environment is None else {"environment_digest": environment.digest}


def _plan(
    project: NotebookProject, owner: Path, params: Mapping[str, Any], environment: PythonEnvironment | None
) -> dict[str, Any]:
    snapshot = project.read()
    environment_digest = None if environment is None else environment.digest
    changed_params = _string_list(params, "parameter_names", alias="changed_parameters")
    changed_cells = _string_list(params, "changed_cell_ids", alias="changed_cells")
    prev_digest = _non_empty_opt_str(params.get("previous_plan_digest"), "previous_plan_digest")
    cells = _resolve_cells(project, params, _latest_runs_with_seq(project, owner, snapshot.project_id))
    fallback_ppath = params.get("parameters_path")
    param_file = Path(fallback_ppath).name if isinstance(fallback_ppath, str) and fallback_ppath else "parameters.json"

    dag_inputs = [{k: v for k, v in c.items() if not k.startswith("_") and k != "stale"} for c in cells]
    try:
        dag = dag_mod.build_cell_dag(
            dag_inputs, changed_parameters=changed_params, changed_cells=changed_cells, parameters_filename=param_file
        )
    except dag_mod.DagError as exc:
        raise _translate_dag_error(exc) from exc

    cell_by_id = {c["cell_id"]: c for c in cells}
    node_by_id = {n["cell_id"]: n for n in dag["nodes"]}
    topo = dag["topological_order"]

    depths: dict[str, int] = {}
    ordered_cells: list[dict[str, Any]] = []
    clean_cells: list[dict[str, Any]] = []
    changed_upstream: set[str] = set()
    stale_set: set[str] = set()

    for cid in topo:
        node, cell = node_by_id[cid], cell_by_id[cid]
        upstream = node["upstream"]
        depths[cid] = 0 if not upstream else 1 + max(depths[u] for u in upstream)

        rep, run_seq = cell.get("_report"), cell.get("_run_seq")
        rep_inputs = _report_input_map(rep)
        file_pairs, param_sha = _current_file_pairs(project, cell, node["source_sha256"])
        if file_pairs:
            current_digest = _pairs_digest(file_pairs)
            last_digest = cell.get("last_run_digest") or (_pairs_digest(sorted(rep_inputs.items())) if rep_inputs else None)
        else:
            current_digest = _sha256(_json_bytes({
                "cell_id": cid, "source_sha256": node["source_sha256"], "parameters_digest": cell.get("parameters_digest"),
            }))
            last_digest = cell.get("last_run_digest")

        ppath = cell.get("parameters_path")
        param_file_changed = bool(
            isinstance(ppath, str) and ppath and ppath in rep_inputs and param_sha is not None and rep_inputs[ppath] != param_sha
        )
        direct_param_reasons = [r for r in node["stale_reasons"] if r.startswith("parameter:")]
        direct_param = bool(direct_param_reasons or param_file_changed)

        environment_changed = rep is not None and (
            RecordedEnvironment.from_metadata(rep["request"]["environment"]).digest != environment_digest
        )
        last_status, last_action_id = cell.get("last_status"), cell.get("last_action_id")
        never_run = last_action_id is None and last_digest is None and last_status is None
        digest_changed = last_digest is not None and last_digest != current_digest
        failed_last = last_status is not None and last_status != "succeeded"
        explicit_changed = cid in changed_cells or cell.get("stale") is True
        upstream_newer = [
            u for u in upstream
            if (u_seq := cell_by_id[u].get("_run_seq")) is not None and run_seq is not None and u_seq > run_seq
        ]
        stale_upstreams = [u for u in upstream if u in changed_upstream]
        unrun_upstreams = [u for u in upstream if u in stale_set and u not in changed_upstream]

        causes = [
            *direct_param_reasons,
            *(["parameter_file_changed"] if param_file_changed else []),
            *(["cell_changed"] if explicit_changed else []),
            *(["inputs_changed"] if digest_changed and not param_file_changed else []),
            *(["environment_changed"] if environment_changed else []),
            *([f"last_status:{last_status}"] if failed_last else []),
            *(f"upstream:{u}" for u in stale_upstreams),
            *(f"upstream_newer:{u}" for u in upstream_newer),
        ]
        stale_reason: str | None = None
        if direct_param:
            stale_reason = "parameter_changed"
            changed_upstream.add(cid)
        elif explicit_changed or digest_changed or failed_last or stale_upstreams or upstream_newer:
            stale_reason = "upstream_cell_changed"
            changed_upstream.add(cid)
        elif environment_changed:
            stale_reason = "environment_changed"
            changed_upstream.add(cid)
        elif never_run:
            stale_reason = "never_run"
            causes.append("never_run")
        elif unrun_upstreams:
            stale_reason = "upstream_cell_changed"
            causes.extend(f"upstream_unrun:{u}" for u in unrun_upstreams)
            changed_upstream.add(cid)

        title = str(cell.get("title") or (Path(cell["code_path"]).stem if cell.get("code_path") else cid))
        base_entry = {
            "cell_id": cid, "title": title, "code_path": cell.get("code_path"), "parameters_path": ppath,
            "depth": depths[cid], "depends_on": list(upstream), "downstream": list(node["downstream"]),
            "defined_vars": list(node["defined_vars"]), "referenced_vars": list(node["referenced_vars"]),
            "referenced_params": list(node["referenced_params"]),
            "last_action_id": last_action_id, "last_status": last_status,
            "last_run_digest": last_digest, "current_digest": current_digest,
        }
        if stale_reason is not None:
            stale_set.add(cid)
            ordered_cells.append({**base_entry, "stale_reason": stale_reason, "stale_causes": causes})
        else:
            clean_cells.append({**base_entry, "state": "current"})

    plan_digest = _sha256(_json_bytes({
        "project_id": snapshot.project_id, "project_revision": snapshot.revision, "dag_digest": dag["dag_digest"],
        "parameter_names": changed_params, "changed_cell_ids": changed_cells,
        "ordered_cells": [
            {k: c[k] for k in ("cell_id", "depth", "stale_reason", "last_run_digest", "current_digest")}
            for c in ordered_cells
        ],
        **_environment_binding(environment),
    }))
    return {
        "project_id": snapshot.project_id, "project_revision": snapshot.revision,
        "parameter_names": changed_params, "changed_cell_ids": changed_cells,
        "topological_order": topo, "edges": dag["edges"],
        "ordered_cells": ordered_cells, "affected_count": len(ordered_cells),
        "clean_cells": clean_cells, "clean_count": len(clean_cells),
        "dag_digest": dag["dag_digest"], "plan_digest": plan_digest,
        "previous_plan_digest": prev_digest,
        "plan_stale": bool(prev_digest is not None and prev_digest != plan_digest),
        "auto_executed": False,
    }


def preview_reactive_run(project: NotebookProject, owner: Path, params: Mapping[str, Any]) -> dict[str, Any]:
    """Build deterministic, revision-fenced, approval-digested re-run preview (never auto-executes)."""
    from . import notebook_experiment as exp

    environment = exp.cell_environment(project, owner)
    timeout_seconds = _bounded_int(
        params.get("timeout_seconds"), "timeout_seconds", 1, TIMEOUT_SECONDS_MAX, cell_seconds(None, environment)
    )
    output_bytes_max = _bounded_int(
        params.get("output_bytes_max"), "output_bytes_max", _MIN_OUTPUT_BYTES, _MAX_OUTPUT_BYTES, 65_536
    )
    action_map = params.get("action_ids")
    if action_map is None:
        action_map = {}
    elif not isinstance(action_map, dict) or not all(
        isinstance(k, str) and isinstance(v, str) and v for k, v in action_map.items()
    ):
        raise ReactiveError(ReactiveErrorCode.INVALID, "action_ids must map cell_id strings to action_id strings")

    plan = _plan(project, owner, params, environment)
    extra_inputs = list(params.get("inputs") or [])
    raw_by_id = {c["cell_id"]: c for c in (params.get("cells") or ()) if isinstance(c, Mapping) and "cell_id" in c}

    ordered_steps: list[dict[str, Any]] = []
    deterministic_steps: list[dict[str, Any]] = []
    for idx, cell in enumerate(plan["ordered_cells"], start=1):
        cid, cpath = cell["cell_id"], cell.get("code_path")
        raw_cell = raw_by_id.get(cid, {})
        cell_inputs = list(raw_cell.get("inputs") or extra_inputs)
        ppath = raw_cell.get("parameters_path") if "parameters_path" in raw_cell else cell.get("parameters_path")
        aid = action_map.get(cid) or f"rx-{uuid4().hex[:16]}"
        if isinstance(cpath, str) and cpath:
            req, meta, cell_approval_digest = exp._request(project, {
                "action_id": aid, "code_path": cpath, "inputs": cell_inputs, "parameters_path": ppath,
                "timeout_seconds": timeout_seconds, "output_bytes_max": output_bytes_max,
            }, environment)
            if isinstance(meta.get("environment"), dict):
                meta = {**meta, "environment": {k: v for k, v in meta["environment"].items() if k != "executable"}}
            aid, executable = req.action_id, True
        else:
            meta, executable = None, False
            cell_approval_digest = _sha256(_json_bytes({
                "project_id": plan["project_id"], "project_revision": plan["project_revision"],
                "cell_id": cid, "current_digest": cell["current_digest"],
                "timeout_seconds": timeout_seconds, "output_bytes_max": output_bytes_max,
            }))
        ordered_steps.append({
            "order": idx, "cell_id": cid, "title": cell["title"], "code_path": cpath,
            "depth": cell["depth"], "stale_reason": cell["stale_reason"], "stale_causes": cell["stale_causes"],
            "depends_on": cell["depends_on"], "last_run_digest": cell["last_run_digest"],
            "current_digest": cell["current_digest"], "action_id": aid, "inputs": cell_inputs,
            "parameters_path": ppath, "timeout_seconds": timeout_seconds, "output_bytes_max": output_bytes_max,
            "cell_approval_digest": cell_approval_digest, "executable": executable, "request": meta,
        })
        deterministic_steps.append({
            "cell_id": cid, "depth": cell["depth"], "stale_reason": cell["stale_reason"],
            "code_path": cpath, "parameters_path": ppath, "inputs": sorted(cell_inputs),
            "last_run_digest": cell["last_run_digest"], "current_digest": cell["current_digest"],
        })

    plan_digest = _sha256(_json_bytes({
        "project_id": plan["project_id"], "project_revision": plan["project_revision"], "dag_digest": plan["dag_digest"],
        "parameter_names": plan["parameter_names"], "changed_cell_ids": plan["changed_cell_ids"],
        "bounded_timeout_seconds": timeout_seconds, "output_bytes_max": output_bytes_max, "steps": deterministic_steps,
        **_environment_binding(environment),
    }))
    approval_digest = _sha256(_json_bytes({
        "plan_digest": plan_digest,
        "steps": [
            {"cell_id": s["cell_id"], "action_id": s["action_id"], "cell_approval_digest": s["cell_approval_digest"]}
            for s in ordered_steps
        ],
    }))
    prev_digest = _non_empty_opt_str(params.get("previous_plan_digest"), "previous_plan_digest")
    expected_digest = _non_empty_opt_str(params.get("expected_plan_digest"), "expected_plan_digest")
    if expected_digest is not None and expected_digest != plan_digest:
        raise ReactiveError(
            ReactiveErrorCode.STALE_PLAN,
            "reactive run plan changed since preview; refresh reactive_run_preview before approving",
        )
    plan_stale = bool(prev_digest is not None and prev_digest != plan_digest)
    stale_plan_reasons = (
        ["plan_digest_changed", *(["no_stale_cells_remaining"] if not ordered_steps else [])] if plan_stale else []
    )
    return {
        "project_id": plan["project_id"], "project_revision": plan["project_revision"], "dag_digest": plan["dag_digest"],
        "plan_digest": plan_digest, "approval_digest": approval_digest,
        "ordered_steps": ordered_steps, "step_count": len(ordered_steps),
        "clean_cells": plan["clean_cells"], "clean_count": plan["clean_count"],
        "bounded_timeout_seconds": timeout_seconds, "output_bytes_max": output_bytes_max,
        "requires_approval": True, "auto_executed": False,
        "plan_stale": plan_stale, "previous_plan_digest": prev_digest, "stale_plan_reasons": stale_plan_reasons,
        "plan": plan,
    }


def handle(project: NotebookProject, owner: Path, action: str, params: dict) -> dict:
    """Dispatch reactive impact planning and approval-fenced re-run preview actions."""
    if action == "reactive_plan":
        return build_reactive_plan(project, owner, params)
    if action == "reactive_run_preview":
        return preview_reactive_run(project, owner, params)
    raise ReactiveError(ReactiveErrorCode.INVALID, f"unknown reactive action: {action}")
