"""Static AST cell dependency DAG, cycle detection, staleness closure, and approved execution."""

from __future__ import annotations

import ast
import builtins
import hashlib
import heapq
import json
import re
import time
from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any
from uuid import uuid4

from .limits import LIMITS
from .notebook_experiment_widgets import (
    ParameterWidget,
    WidgetError,
    WidgetKind,
    load_widget_specs,
    parse_parameter_widgets,
    validate_widget_overrides,
)
from .notebook_policy import OwnerGrant, Permission, _read_input
from .notebook_policy_run import DispatchJournal, RunState
from .notebook_project import NotebookProject
from .notebook_python_env import RecordedEnvironment

__all__ = (
    "CellSymbols",
    "DagError",
    "DagErrorCode",
    "ParameterWidget",
    "WidgetError",
    "WidgetKind",
    "build_cell_dag",
    "extract_cell_symbols",
    "handle",
    "load_widget_specs",
    "parse_parameter_widgets",
    "stale_closure",
    "validate_widget_overrides",
)

_MAX_SOURCE_BYTES = LIMITS.notebook_experiment_dag_max_source_bytes
_MAX_AST_NODES = LIMITS.notebook_experiment_dag_max_ast_nodes
_MAX_CELLS = LIMITS.notebook_experiment_dag_max_cells
_CELL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}")
_PARAM_CONTAINERS = frozenset({"params", "parameters", "config", "cfg"})
_BUILTINS = frozenset(dir(builtins)) | {
    "__name__",
    "__file__",
    "__doc__",
    "__package__",
    "__spec__",
    "__annotations__",
    "__builtins__",
}


class DagErrorCode(StrEnum):
    INVALID = "invalid_dag"
    SYNTAX_ERROR = "cell_syntax_error"
    CYCLE = "cell_dependency_cycle"
    LIMIT = "dag_limit_exceeded"


class DagError(ValueError):
    """Typed refusal for cell DAG construction, cycle detection, or stale execution."""

    def __init__(self, code: DagErrorCode, detail: str, *, cycle: Sequence[str] = ()) -> None:
        self.code = code
        self.detail = detail
        self.cycle = tuple(cycle)
        super().__init__(f"{code}: {detail}")


@dataclass(frozen=True, slots=True)
class CellSymbols:
    defined_vars: tuple[str, ...]
    referenced_vars: tuple[str, ...]
    referenced_params: tuple[str, ...]
    reads_parameters_file: bool
    source_sha256: str


def _target_names(node: ast.AST) -> list[str]:
    if isinstance(node, ast.Name):
        return [node.id]
    if isinstance(node, (ast.Tuple, ast.List)):
        out: list[str] = []
        for elt in node.elts:
            out.extend(_target_names(elt))
        return out
    if isinstance(node, ast.Starred):
        return _target_names(node.value)
    return []


def _arg_names(args: ast.arguments) -> set[str]:
    names = {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)}
    if args.vararg is not None:
        names.add(args.vararg.arg)
    if args.kwarg is not None:
        names.add(args.kwarg.arg)
    return names


def _collect_local_bindings(body: Sequence[ast.stmt]) -> tuple[set[str], set[str]]:
    """Collect locally assigned names and explicit global/nonlocal names inside a def/class."""
    locals_set: set[str] = set()
    escaped: set[str] = set()

    def walk_stmt(stmt: ast.stmt) -> None:
        if isinstance(stmt, (ast.Global, ast.Nonlocal)):
            escaped.update(stmt.names)
        elif isinstance(stmt, ast.Assign):
            for t in stmt.targets:
                locals_set.update(_target_names(t))
        elif isinstance(stmt, (ast.AnnAssign, ast.AugAssign)) and isinstance(stmt.target, ast.Name):
            locals_set.add(stmt.target.id)
        elif isinstance(stmt, (ast.For, ast.AsyncFor)):
            locals_set.update(_target_names(stmt.target))
            for child in (*stmt.body, *stmt.orelse):
                walk_stmt(child)
        elif isinstance(stmt, (ast.With, ast.AsyncWith)):
            for item in stmt.items:
                if item.optional_vars is not None:
                    locals_set.update(_target_names(item.optional_vars))
            for child in stmt.body:
                walk_stmt(child)
        elif isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            locals_set.add(stmt.name)
        elif isinstance(stmt, (ast.Import, ast.ImportFrom)):
            for alias in stmt.names:
                locals_set.add(alias.asname or alias.name.split(".")[0])
        elif isinstance(stmt, (ast.If, ast.While)):
            for child in (*stmt.body, *stmt.orelse):
                walk_stmt(child)
        elif isinstance(stmt, (ast.Try, ast.TryStar)):
            for child in (*stmt.body, *stmt.orelse, *stmt.finalbody):
                walk_stmt(child)
            for handler in stmt.handlers:
                if handler.name:
                    locals_set.add(handler.name)
                for child in handler.body:
                    walk_stmt(child)

    for s in body:
        walk_stmt(s)
    return locals_set - escaped, escaped


def extract_cell_symbols(
    source: str, *, parameters_filename: str | None = "parameters.json"
) -> CellSymbols:
    """Statically extract top-level defined/referenced variables and parameter keys (zero execution)."""
    if not isinstance(source, str) or "\x00" in source:
        raise DagError(DagErrorCode.INVALID, "cell source must be valid UTF-8 text")
    raw = source.encode("utf-8")
    if len(raw) > _MAX_SOURCE_BYTES:
        raise DagError(DagErrorCode.LIMIT, "cell source exceeds size limit")
    try:
        tree = ast.parse(source, mode="exec")
    except (SyntaxError, ValueError, RecursionError) as exc:
        raise DagError(DagErrorCode.SYNTAX_ERROR, f"invalid Python cell syntax: {exc}") from exc
    if sum(1 for _ in ast.walk(tree)) > _MAX_AST_NODES:
        raise DagError(DagErrorCode.LIMIT, "cell AST exceeds node budget")

    defined: set[str] = set()
    referenced: set[str] = set()
    referenced_params: set[str] = set()
    reads_param_file = False

    def note_param_expr(node: ast.AST) -> None:
        nonlocal reads_param_file
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and parameters_filename
            and (node.value == parameters_filename or node.value.endswith("/" + parameters_filename))
        ):
            reads_param_file = True
        if (
            isinstance(node, ast.Subscript)
            and isinstance(node.value, ast.Name)
            and node.value.id in _PARAM_CONTAINERS
            and isinstance(node.slice, ast.Constant)
            and isinstance(node.slice.value, str)
            and node.slice.value
        ):
            referenced_params.add(node.slice.value)
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "get"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id in _PARAM_CONTAINERS
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
            and node.args[0].value
        ):
            referenced_params.add(node.args[0].value)

    def visit_expr(node: ast.AST | None, local_scope: set[str]) -> None:
        if node is None:
            return
        note_param_expr(node)
        if isinstance(node, ast.Name):
            if (
                isinstance(node.ctx, ast.Load)
                and node.id not in local_scope
                and node.id not in defined
                and node.id not in _BUILTINS
            ):
                referenced.add(node.id)
            return
        if isinstance(node, ast.Lambda):
            for d in (*node.args.defaults, *node.args.kw_defaults):
                visit_expr(d, local_scope)
            visit_expr(node.body, local_scope | _arg_names(node.args))
            return
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
            comp_scope = set(local_scope)
            for idx, gen in enumerate(node.generators):
                visit_expr(gen.iter, local_scope if idx == 0 else comp_scope)
                comp_scope.update(_target_names(gen.target))
                for cond in gen.ifs:
                    visit_expr(cond, comp_scope)
            if isinstance(node, ast.DictComp):
                visit_expr(node.key, comp_scope)
                visit_expr(node.value, comp_scope)
            else:
                visit_expr(node.elt, comp_scope)
            return
        if isinstance(node, ast.NamedExpr):
            visit_expr(node.value, local_scope)
            (local_scope if local_scope else defined).add(node.target.id)
            return
        for child in ast.iter_child_nodes(node):
            visit_expr(child, local_scope)

    def visit_target_loads(node: ast.AST, local_scope: set[str]) -> None:
        if isinstance(node, ast.Name):
            return
        if isinstance(node, (ast.Tuple, ast.List)):
            for elt in node.elts:
                visit_target_loads(elt, local_scope)
        elif isinstance(node, ast.Starred):
            visit_target_loads(node.value, local_scope)
        elif isinstance(node, ast.Attribute):
            visit_expr(node.value, local_scope)
        elif isinstance(node, ast.Subscript):
            visit_expr(node.value, local_scope)
            visit_expr(node.slice, local_scope)

    def visit_stmt(stmt: ast.stmt, local_scope: set[str], *, top_level: bool) -> None:
        if isinstance(stmt, ast.Assign):
            visit_expr(stmt.value, local_scope)
            for target in stmt.targets:
                visit_target_loads(target, local_scope)
                (defined if top_level else local_scope).update(_target_names(target))
            return
        if isinstance(stmt, ast.AnnAssign):
            visit_expr(stmt.annotation, local_scope)
            visit_expr(stmt.value, local_scope)
            visit_target_loads(stmt.target, local_scope)
            if stmt.value is not None and isinstance(stmt.target, ast.Name):
                (defined if top_level else local_scope).add(stmt.target.id)
            return
        if isinstance(stmt, ast.AugAssign):
            if isinstance(stmt.target, ast.Name):
                if (
                    stmt.target.id not in local_scope
                    and stmt.target.id not in defined
                    and stmt.target.id not in _BUILTINS
                ):
                    referenced.add(stmt.target.id)
            else:
                visit_target_loads(stmt.target, local_scope)
            visit_expr(stmt.value, local_scope)
            if isinstance(stmt.target, ast.Name):
                (defined if top_level else local_scope).add(stmt.target.id)
            return
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            for alias in stmt.names:
                if alias.name != "*":
                    (defined if top_level else local_scope).add(alias.asname or alias.name.split(".")[0])
            return
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for expr in (*stmt.decorator_list, *stmt.args.defaults, *stmt.args.kw_defaults):
                visit_expr(expr, local_scope)
            for arg in (*stmt.args.posonlyargs, *stmt.args.args, *stmt.args.kwonlyargs):
                visit_expr(arg.annotation, local_scope)
            visit_expr(stmt.returns, local_scope)
            (defined if top_level else local_scope).add(stmt.name)
            inner_locals, _ = _collect_local_bindings(stmt.body)
            fn_scope = local_scope | _arg_names(stmt.args) | inner_locals
            for child in stmt.body:
                visit_stmt(child, fn_scope, top_level=False)
            return
        if isinstance(stmt, ast.ClassDef):
            for expr in (*stmt.decorator_list, *stmt.bases):
                visit_expr(expr, local_scope)
            for kw in stmt.keywords:
                visit_expr(kw.value, local_scope)
            (defined if top_level else local_scope).add(stmt.name)
            class_locals, _ = _collect_local_bindings(stmt.body)
            cls_scope = local_scope | class_locals
            for child in stmt.body:
                visit_stmt(child, cls_scope, top_level=False)
            return
        if isinstance(stmt, (ast.For, ast.AsyncFor)):
            visit_expr(stmt.iter, local_scope)
            visit_target_loads(stmt.target, local_scope)
            (defined if top_level else local_scope).update(_target_names(stmt.target))
            for child in (*stmt.body, *stmt.orelse):
                visit_stmt(child, local_scope, top_level=top_level)
            return
        if isinstance(stmt, (ast.With, ast.AsyncWith)):
            for item in stmt.items:
                visit_expr(item.context_expr, local_scope)
                if item.optional_vars is not None:
                    visit_target_loads(item.optional_vars, local_scope)
                    (defined if top_level else local_scope).update(_target_names(item.optional_vars))
            for child in stmt.body:
                visit_stmt(child, local_scope, top_level=top_level)
            return
        if isinstance(stmt, (ast.If, ast.While)):
            visit_expr(stmt.test, local_scope)
            for child in (*stmt.body, *stmt.orelse):
                visit_stmt(child, local_scope, top_level=top_level)
            return
        if isinstance(stmt, (ast.Try, ast.TryStar)):
            for child in stmt.body:
                visit_stmt(child, local_scope, top_level=top_level)
            for handler in stmt.handlers:
                visit_expr(handler.type, local_scope)
                h_scope = set(local_scope) | ({handler.name} if handler.name else set())
                for child in handler.body:
                    visit_stmt(child, h_scope, top_level=top_level)
            for child in (*stmt.orelse, *stmt.finalbody):
                visit_stmt(child, local_scope, top_level=top_level)
            return
        if isinstance(stmt, (ast.Global, ast.Nonlocal, ast.Pass, ast.Break, ast.Continue)):
            return
        for child in ast.iter_child_nodes(stmt):
            visit_expr(child, local_scope)

    for statement in tree.body:
        visit_stmt(statement, set(), top_level=True)

    return CellSymbols(
        defined_vars=tuple(sorted(defined)),
        referenced_vars=tuple(sorted(referenced)),
        referenced_params=tuple(sorted(referenced_params)),
        reads_parameters_file=reads_param_file,
        source_sha256=hashlib.sha256(raw).hexdigest(),
    )


def _find_cycle(order: Sequence[str], adj: Mapping[str, list[str]]) -> tuple[str, ...]:
    color: dict[str, int] = {cid: 0 for cid in order}
    stack: list[str] = []
    pos: dict[str, int] = {}

    def dfs(u: str) -> tuple[str, ...] | None:
        color[u] = 1
        pos[u] = len(stack)
        stack.append(u)
        for v in adj[u]:
            if color[v] == 1:
                return (*stack[pos[v] :], v)
            if color[v] == 0:
                found = dfs(v)
                if found is not None:
                    return found
        stack.pop()
        color[u] = 2
        return None

    for cid in order:
        if color[cid] == 0:
            found = dfs(cid)
            if found is not None:
                return found
    return ()


def build_cell_dag(
    cells: Sequence[Mapping[str, Any]],
    *,
    changed_parameters: Sequence[str] = (),
    changed_cells: Sequence[str] = (),
    parameters_filename: str | None = "parameters.json",
) -> dict[str, Any]:
    """Build static AST dependency DAG, refuse cycles cleanly, and compute topological staleness."""
    if not isinstance(cells, Sequence) or isinstance(cells, (str, bytes)):
        raise DagError(DagErrorCode.INVALID, "cells must be a list")
    if not 1 <= len(cells) <= _MAX_CELLS:
        raise DagError(DagErrorCode.LIMIT, f"cell count must be 1..{_MAX_CELLS}")

    order: list[str] = []
    index_of: dict[str, int] = {}
    symbols_by_id: dict[str, CellSymbols] = {}
    meta_by_id: dict[str, Mapping[str, Any]] = {}
    producers: dict[str, list[str]] = {}

    for idx, cell in enumerate(cells):
        if not isinstance(cell, Mapping):
            raise DagError(DagErrorCode.INVALID, "each cell entry must be an object")
        cid = cell.get("cell_id")
        if not isinstance(cid, str) or not _CELL_ID.fullmatch(cid):
            raise DagError(DagErrorCode.INVALID, f"invalid cell_id: {cid!r}")
        if cid in index_of:
            raise DagError(DagErrorCode.INVALID, f"duplicate cell_id: {cid}")
        source = cell.get("source")
        if not isinstance(source, str):
            raise DagError(DagErrorCode.INVALID, f"missing source for cell {cid}")
        pfile = Path(cell["parameters_path"]).name if cell.get("parameters_path") else parameters_filename
        sym = extract_cell_symbols(source, parameters_filename=pfile)
        order.append(cid)
        index_of[cid] = idx
        symbols_by_id[cid] = sym
        meta_by_id[cid] = cell
        for var in sym.defined_vars:
            producers.setdefault(var, []).append(cid)

    edge_vars: dict[tuple[str, str], set[str]] = {}
    for cid in order:
        sym = symbols_by_id[cid]
        for var in sym.referenced_vars:
            for upstream in producers.get(var, ()):
                if upstream != cid:
                    edge_vars.setdefault((upstream, cid), set()).add(var)
        explicit = meta_by_id[cid].get("depends_on") or ()
        if not isinstance(explicit, (list, tuple)):
            raise DagError(DagErrorCode.INVALID, f"depends_on must be a list for {cid}")
        for upstream in explicit:
            if upstream not in index_of:
                raise DagError(DagErrorCode.INVALID, f"unknown upstream cell {upstream} for {cid}")
            if upstream == cid:
                raise DagError(DagErrorCode.CYCLE, f"self dependency on {cid}", cycle=(cid, cid))
            edge_vars.setdefault((upstream, cid), set())

    adj: dict[str, list[str]] = {cid: [] for cid in order}
    upstream_map: dict[str, list[str]] = {cid: [] for cid in order}
    indegree: dict[str, int] = {cid: 0 for cid in order}
    for u, v in sorted(edge_vars, key=lambda pair: (index_of[pair[0]], index_of[pair[1]])):
        adj[u].append(v)
        upstream_map[v].append(u)
        indegree[v] += 1

    heap = [(index_of[cid], cid) for cid in order if indegree[cid] == 0]
    heapq.heapify(heap)
    topo: list[str] = []
    while heap:
        _, u = heapq.heappop(heap)
        topo.append(u)
        for v in adj[u]:
            indegree[v] -= 1
            if indegree[v] == 0:
                heapq.heappush(heap, (index_of[v], v))

    if len(topo) != len(order):
        cycle = _find_cycle(order, adj)
        raise DagError(
            DagErrorCode.CYCLE,
            "circular cell dependency: " + " -> ".join(cycle),
            cycle=cycle,
        )

    changed_param_set = {p for p in changed_parameters if isinstance(p, str) and p}
    changed_cell_set = set(changed_cells)
    for bad in sorted(changed_cell_set - set(order)):
        raise DagError(DagErrorCode.INVALID, f"unknown changed cell: {bad}")

    stale_reasons: dict[str, list[str]] = {cid: [] for cid in order}
    for cid in topo:
        cell = meta_by_id[cid]
        sym = symbols_by_id[cid]
        reasons = stale_reasons[cid]
        if cid in changed_cell_set:
            reasons.append("cell_changed")
        if cell.get("stale") is True:
            reasons.append("inputs_changed")
        if changed_param_set:
            declared_keys = set(cell.get("parameter_keys") or ())
            direct_keys = (set(sym.referenced_params) | set(sym.referenced_vars) | declared_keys) & changed_param_set
            if direct_keys:
                reasons.extend(f"parameter:{k}" for k in sorted(direct_keys))
            elif (
                (sym.reads_parameters_file or bool(cell.get("parameters_path")))
                and not sym.referenced_params
                and not declared_keys
            ):
                reasons.extend(f"parameter:{k}" for k in sorted(changed_param_set))
        for up in upstream_map[cid]:
            if stale_reasons[up]:
                reasons.append(f"upstream:{up}")

    stale_cells = [cid for cid in topo if stale_reasons[cid]]
    nodes = []
    for cid in order:
        cell = meta_by_id[cid]
        sym = symbols_by_id[cid]
        is_stale = bool(stale_reasons[cid])
        last_status = cell.get("last_status")
        state = "stale" if is_stale else ("current" if last_status == "succeeded" else "unrun")
        nodes.append(
            {
                "cell_id": cid,
                "code_path": cell.get("code_path"),
                "parameters_path": cell.get("parameters_path"),
                "defined_vars": list(sym.defined_vars),
                "referenced_vars": list(sym.referenced_vars),
                "referenced_params": list(sym.referenced_params),
                "reads_parameters_file": sym.reads_parameters_file,
                "source_sha256": sym.source_sha256,
                "upstream": upstream_map[cid],
                "downstream": adj[cid],
                "stale": is_stale,
                "stale_reasons": stale_reasons[cid],
                "state": state,
                "last_action_id": cell.get("last_action_id"),
                "last_status": last_status,
            }
        )
    edges = [
        {"from": u, "to": v, "vars": sorted(edge_vars[(u, v)])}
        for u, v in sorted(edge_vars, key=lambda pair: (index_of[pair[0]], index_of[pair[1]]))
    ]
    body = {"topological_order": topo, "edges": edges, "nodes": nodes, "stale_cells": stale_cells}
    dag_digest = hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    ).hexdigest()
    return {**body, "stale_count": len(stale_cells), "dag_digest": dag_digest}


def stale_closure(
    cells: Sequence[Mapping[str, Any]],
    *,
    changed_parameters: Sequence[str] = (),
    changed_cells: Sequence[str] = (),
) -> list[str]:
    """Return the exact topological list of stale cells affected by parameter or cell changes."""
    return build_cell_dag(
        cells, changed_parameters=changed_parameters, changed_cells=changed_cells
    )["stale_cells"]


def _latest_runs_by_code_path(
    project: NotebookProject, owner: Path, project_id: str
) -> dict[str, dict[str, Any]]:
    from . import notebook_experiment as exp

    journal = DispatchJournal(owner, project_root=project.root)
    latest: dict[str, dict[str, Any]] = {}
    with closing(exp._connect(owner)) as conn:
        rows = conn.execute(
            "SELECT action FROM runs WHERE project=? ORDER BY rowid DESC LIMIT 200", (project_id,)
        ).fetchall()
        for row in rows:
            outcome = journal.inspect(project_id, row["action"])
            if outcome is None:
                continue
            report = exp._report(project, conn, outcome)
            cpath = report["request"].get("code_path")
            if isinstance(cpath, str) and cpath not in latest:
                latest[cpath] = report
    return latest


def _needs_run(report: Mapping[str, Any], environment_digest: str | None) -> bool:
    """A result is current only for its own inputs and Python environment."""
    recorded = RecordedEnvironment.from_metadata(report["request"]["environment"])
    return bool(report["stale"] or report["status"] != "succeeded" or recorded.digest != environment_digest)


def _resolve_project_cells(
    project: NotebookProject, owner: Path, params: Mapping[str, Any]
) -> list[dict[str, Any]]:
    from . import notebook_experiment as exp

    project_id = project.read().project_id
    latest = _latest_runs_by_code_path(project, owner, project_id)
    environment = exp.cell_environment(project, owner)
    environment_digest = None if environment is None else environment.digest
    if "cells" in params and params["cells"] is not None:
        raw_cells = params["cells"]
        if not isinstance(raw_cells, list) or not raw_cells:
            raise DagError(DagErrorCode.INVALID, "cells must be a non-empty list")
        resolved: list[dict[str, Any]] = []
        for entry in raw_cells:
            if not isinstance(entry, Mapping):
                raise DagError(DagErrorCode.INVALID, "cell entry must be an object")
            item = dict(entry)
            cpath = item.get("code_path")
            if "source" not in item and isinstance(cpath, str):
                item["source"] = _read_input(project.root, cpath).decode("utf-8")
            if isinstance(cpath, str) and cpath in latest:
                rep = latest[cpath]
                item.setdefault("last_action_id", rep["action_id"])
                item.setdefault("last_status", rep["status"])
                if "stale" not in item:
                    item["stale"] = _needs_run(rep, environment_digest)
            resolved.append(item)
        return resolved

    code_paths = params.get("code_paths")
    if code_paths is None:
        from . import notebook_files as files

        code_paths = [p for p in files.inventory(project)[0] if p.endswith(".py")]
    if not isinstance(code_paths, list) or not code_paths:
        raise DagError(DagErrorCode.INVALID, "no Python cells found in project")
    parameters_path = params.get("parameters_path")
    extra_inputs = params.get("inputs") or []
    resolved = []
    for cpath in code_paths:
        if not isinstance(cpath, str):
            raise DagError(DagErrorCode.INVALID, "code_paths entries must be strings")
        source = _read_input(project.root, cpath).decode("utf-8")
        rep = latest.get(cpath)
        resolved.append(
            {
                "cell_id": cpath,
                "code_path": cpath,
                "source": source,
                "parameters_path": parameters_path or (rep["request"].get("parameters_path") if rep else None),
                "inputs": list(extra_inputs),
                "last_action_id": rep["action_id"] if rep else None,
                "last_status": rep["status"] if rep else None,
                "stale": rep is None or _needs_run(rep, environment_digest),
            }
        )
    return resolved


def handle(project: NotebookProject, owner: Path, action: str, params: dict) -> dict:
    """Handle explicit owner DAG inspection and human-approved stale-cell execution."""
    if action == "dag_inspect":
        cells = _resolve_project_cells(project, owner, params)
        return build_cell_dag(
            cells,
            changed_parameters=params.get("changed_parameters") or (),
            changed_cells=params.get("changed_cells") or (),
        )
    if action not in {"dag_run_preview", "dag_run_stale"}:
        raise DagError(DagErrorCode.INVALID, f"unknown dag action: {action}")

    from . import notebook_experiment as exp

    cells = _resolve_project_cells(project, owner, params)
    dag = build_cell_dag(
        cells,
        changed_parameters=params.get("changed_parameters") or (),
        changed_cells=params.get("changed_cells") or (),
    )
    by_id = {c["cell_id"]: c for c in cells}
    stale_ids = dag["stale_cells"]
    if not stale_ids:
        raise DagError(DagErrorCode.INVALID, "no stale cells to run")

    action_map = params.get("action_ids")
    if action == "dag_run_stale":
        if not isinstance(action_map, dict):
            raise DagError(DagErrorCode.INVALID, "action_ids mapping required for dag_run_stale")
    else:
        action_map = {} if action_map is None else action_map
        if not isinstance(action_map, dict):
            raise DagError(DagErrorCode.INVALID, "action_ids must be an object")

    environment = exp.cell_environment(project, owner)
    planned: list[tuple[str, Any, dict[str, Any], str]] = []
    plan_items: list[dict[str, Any]] = []
    for cid in stale_ids:
        cell = by_id[cid]
        cpath = cell.get("code_path")
        if not isinstance(cpath, str) or not cpath:
            raise DagError(DagErrorCode.INVALID, f"cell {cid} requires project code_path to execute")
        aid = action_map.get(cid) or f"dag-{uuid4().hex[:16]}"
        cell_params = {
            "action_id": aid,
            "code_path": cpath,
            "inputs": list(cell.get("inputs") or params.get("inputs") or []),
            "parameters_path": cell.get("parameters_path") or params.get("parameters_path"),
            "timeout_seconds": params.get("timeout_seconds"),
            "output_bytes_max": params.get("output_bytes_max", 65536),
        }
        req, meta, cell_digest = exp._request(project, cell_params, environment)
        planned.append((cid, req, meta, cell_digest))
        plan_items.append({"cell_id": cid, "action_id": req.action_id, "cell_digest": cell_digest, "request": meta})

    basis = {
        "project_id": project.read().project_id,
        "dag_digest": dag["dag_digest"],
        "stale_cells": stale_ids,
        "plan": [{"cell_id": p["cell_id"], "action_id": p["action_id"], "cell_digest": p["cell_digest"]} for p in plan_items],
    }
    approval_digest = hashlib.sha256(
        json.dumps(basis, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    ).hexdigest()
    if action == "dag_run_preview":
        return {
            "approval_digest": approval_digest,
            "dag": dag,
            "action_ids": {p["cell_id"]: p["action_id"] for p in plan_items},
            "plan": plan_items,
        }
    if params.get("approval_digest") != approval_digest:
        raise DagError(DagErrorCode.INVALID, "review current stale-run approval digest")

    journal = DispatchJournal(owner, project_root=project.root)
    executed: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    halted_by: str | None = None
    with closing(exp._connect(owner)) as conn:
        for cid, req, meta, cell_digest in planned:
            if halted_by is not None:
                skipped.append({"cell_id": cid, "reason": f"upstream_failed:{halted_by}"})
                continue
            with conn:
                conn.execute(
                    "INSERT OR IGNORE INTO runs VALUES (?, ?, ?, ?, NULL)",
                    (req.project_id, req.action_id, cell_digest, exp._json(meta)),
                )
            saved = exp._saved(conn, req.project_id, req.action_id)
            if saved["approval_digest"] != cell_digest:
                raise DagError(DagErrorCode.INVALID, f"action {req.action_id} reviewed with another revision")
            prior = journal.inspect(req.project_id, req.action_id)
            start = time.monotonic()
            grant = OwnerGrant(req.digest, project.root, frozenset({Permission.READ, Permission.EXECUTE}))
            current = project.read()
            outcome = journal.dispatch(
                req, grant, current_project_id=current.project_id, current_revision=current.revision
            )
            if prior is None:
                with conn:
                    conn.execute(
                        "UPDATE runs SET elapsed=? WHERE project=? AND action=? AND elapsed IS NULL",
                        (time.monotonic() - start, req.project_id, req.action_id),
                    )
            report = exp._report(project, conn, outcome)
            executed.append({"cell_id": cid, "report": report})
            if outcome.state != RunState.SUCCEEDED:
                halted_by = cid
    updated = _resolve_project_cells(project, owner, {**params, "changed_cells": [], "changed_parameters": []})
    return {"executed": executed, "skipped": skipped, "halted_by": halted_by, "dag": build_cell_dag(updated)}
