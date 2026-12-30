"""Offline-first headless JSON Graph CLI for Flywheel ergonomics.

Exposes `synth-code graph <init|status|node|edge|diff|commit|ui>` with
machine-readable JSON output by default over any local notebook workspace.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import quote

from . import notebook_chautauqua as chautauqua
from . import notebook_person as person
from . import notebook_theory as theory
from .limits import LIMITS
from .notebook_graph import backs
from .notebook_graph_store import (
    GRAPH_EDGE_KINDS,
    GRAPH_NODE_KINDS,
    GraphCLIError,
    _require_text,
    _validate_links,
    _validate_node_id,
    chautauqua_overview,
    commit_staged,
    compute_diff,
    drop_staged,
    effective_graph,
    init_committed_state,
    lean_place,
    load_commits_for_project,
    normalize_mutation_payload,
    resolve_owner_dir,
    stage_mutation,
)
from .notebook_project import NotebookProject, ProjectError

__all__ = (
    "GRAPH_EDGE_KINDS",
    "GRAPH_NODE_KINDS",
    "GraphCLIError",
    "_validate_links",
    "chautauqua_overview",
    "commit_staged",
    "compute_diff",
    "dispatch",
    "effective_graph",
    "graph_status",
    "init_workspace",
    "inspect_node",
    "register_parser",
    "resolve_owner_dir",
    "run_cli",
    "stage_mutation",
    "ui_descriptor",
)


def init_workspace(
    workspace: Path, *, title: str | None = None, owner: Path | None = None
) -> dict[str, Any]:
    """Initialize a local notebook + graph workspace cleanly (idempotent; refuses corrupt overwrite)."""
    raw_str = str(workspace)
    if not raw_str or "\x00" in raw_str:
        raise GraphCLIError("path_violation", "workspace path is invalid")
    target = workspace.expanduser().absolute()
    if target.is_symlink():
        raise GraphCLIError("path_violation", "workspace path must not be a symlink")
    created = False
    if os.path.lexists(target / ".synth-notebook"):
        try:
            project = NotebookProject.open(target)
        except ProjectError as exc:
            raise GraphCLIError("invalid_existing_workspace", f"refusing to overwrite invalid workspace: {exc}") from exc
    else:
        chosen_title = _require_text(title or target.name or "Research Notebook", "title", maximum=256)
        try:
            project = NotebookProject.create(target, chosen_title)
        except ProjectError as exc:
            raise GraphCLIError("init_failed", str(exc)) from exc
        created = True
    snapshot = project.read()
    owner_dir = resolve_owner_dir(project.root, owner, create=True)
    state = init_committed_state(project)
    return {
        "schema": "synth.notebook-graph-init.v1",
        "status": "initialized" if created else "already_initialized",
        "idempotent": not created,
        "project_id": snapshot.project_id,
        "title": snapshot.title,
        "revision": snapshot.revision,
        "workspace": str(project.root),
        "head_commit": state["head_commit"],
        "owner": str(owner_dir),
    }


def graph_status(project: NotebookProject, owner: Path) -> dict[str, Any]:
    """Return compact JSON summary of committed graph, unlinked items, stage, and Chautauqua Lite."""
    owner_dir = resolve_owner_dir(project.root, owner, create=True)
    snapshot = project.read()
    committed_view = effective_graph(project, owner_dir, include_staged=False)
    staged_diff = compute_diff(project, owner_dir)
    commits = load_commits_for_project(owner_dir, snapshot.project_id)
    nodes, edges = committed_view["nodes"], committed_view["edges"]

    nodes_by_kind: dict[str, int] = {kind: 0 for kind in GRAPH_NODE_KINDS}
    derived_by_kind: dict[str, int] = {}
    for node in nodes.values():
        kind = node["kind"]
        derived_by_kind[kind] = derived_by_kind.get(kind, 0) + 1
        mapped = "theory" if kind == "proof" else kind
        if mapped in nodes_by_kind:
            nodes_by_kind[mapped] += 1

    edges_by_kind: dict[str, int] = {}
    degree: dict[str, int] = {nid: 0 for nid in nodes}
    backed: set[str] = set()
    for edge in edges:
        edges_by_kind[edge["kind"]] = edges_by_kind.get(edge["kind"], 0) + 1
        src, dst = edge["source"], edge["target"]
        if src in degree:
            degree[src] += 1
        if dst in degree:
            degree[dst] += 1
        if src in nodes and dst in nodes:
            backed.update(claim for claim, other in ((src, dst), (dst, src))
                          if backs(edge["kind"], nodes[other], from_work=other == src))

    orphan_nodes = [
        {"id": nid, "kind": nodes[nid]["kind"], "title": nodes[nid]["title"]}
        for nid in sorted(nodes) if degree[nid] == 0
    ]
    unbacked_claims = [
        {"id": nid, "kind": nodes[nid]["kind"], "title": nodes[nid]["title"]}
        for nid in sorted(nodes) if nodes[nid]["kind"] in {"claim", "question"} and nid not in backed
    ]
    return {
        "schema": "synth.notebook-graph-status.v1",
        "project_id": snapshot.project_id,
        "project_title": snapshot.title,
        "project_revision": snapshot.revision,
        "workspace": str(project.root),
        "head_commit": committed_view["committed"]["head_commit"],
        "commit_count": len(commits),
        "nodes_total": len(nodes),
        "edges_total": len(edges),
        "nodes_by_kind": nodes_by_kind,
        "derived_by_kind": derived_by_kind,
        "edges_by_kind": edges_by_kind,
        "unlinked": {
            "orphan_count": len(orphan_nodes), "unbacked_count": len(unbacked_claims),
            "orphan_nodes": orphan_nodes[:LIMITS.notebook_graph_check_rows_max], "unbacked_claims": unbacked_claims[:LIMITS.notebook_graph_check_rows_max],
        },
        "link_errors": [{"id": nid, **fault} for nid in sorted(nodes) for fault in nodes[nid].get("link_errors", ())],
        "staged": {
            "count": staged_diff["staged_count"], "has_changes": staged_diff["has_changes"],
            "nodes_added": len(staged_diff["nodes"]["added"]),
            "nodes_updated": len(staged_diff["nodes"]["updated"]),
            "nodes_removed": len(staged_diff["nodes"]["removed"]),
            "edges_added": len(staged_diff["edges"]["added"]),
            "edges_removed": len(staged_diff["edges"]["removed"]),
        },
        "chautauqua": chautauqua_overview(project, owner_dir),
    }


def inspect_node(
    project: NotebookProject, owner: Path, node_id: str, *, include_staged: bool = True
) -> dict[str, Any]:
    """Inspect a node, its incoming/outgoing edges, and Chautauqua Lite details if applicable."""
    clean_id = _validate_node_id(node_id)
    owner_dir = resolve_owner_dir(project.root, owner, create=True)
    eff = effective_graph(project, owner_dir, include_staged=include_staged)
    node = eff["nodes"].get(clean_id)
    if node is None:
        raise GraphCLIError("unknown_node", f"node not found: {clean_id}")
    outgoing = [e for e in eff["edges"] if e["source"] == clean_id]
    incoming = [e for e in eff["edges"] if e["target"] == clean_id]
    chautauqua_info: dict[str, Any] | None = None
    lean_file, lean_name = lean_place(node)
    if isinstance(lean_file, str) and lean_file.endswith(".lean") and isinstance(lean_name, str):
        snapshot = project.read()
        receipts = theory._project_receipts(owner_dir, snapshot.project_id)
        chautauqua_info = chautauqua.chautauqua_summary(
            project, owner_dir, snapshot, receipts, file=lean_file, name=lean_name
        )
    return {
        "schema": "synth.notebook-graph-node.v1",
        "project_id": eff["committed"]["project_id"],
        "node": node, "outgoing": outgoing, "incoming": incoming, "chautauqua": chautauqua_info,
    }


def ui_descriptor(
    project: NotebookProject, *, focus_node_id: str | None = None, open_gui: bool = False
) -> dict[str, Any]:
    """Build headless launch descriptor / deep-link JSON for opening the Graph panel in Synth Code."""
    snapshot = project.read()
    focus = _validate_node_id(focus_node_id) if focus_node_id is not None else None
    query = f"project={quote(snapshot.project_id)}&workspace={quote(str(project.root))}"
    if focus is not None:
        query += f"&node={quote(focus)}"
    deep_link = f"synth-code://notebook/graph?{query}"
    opened, open_reason = False, None
    if open_gui:
        opener = ["open", deep_link] if sys.platform == "darwin" else ["xdg-open", deep_link]
        try:
            proc = subprocess.run(opener, check=False, capture_output=True, text=True, timeout=LIMITS.notebook_graph_open_timeout_seconds)
            opened = proc.returncode == 0
            if not opened:
                open_reason = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        except OSError as exc:
            open_reason = str(exc)
    return {
        "schema": "synth.notebook-graph-ui.v1",
        "project_id": snapshot.project_id,
        "project_title": snapshot.title,
        "workspace": str(project.root),
        "panel": "graph",
        "deep_link": deep_link,
        "command": ["synth-code", "--workspace", str(project.root), "notebook", "open", focus or "graph"],
        "focus_node_id": focus,
        "opened": opened,
        "headless": not open_gui,
        **({"open_reason": open_reason} if open_reason else {}),
    }


def _leaf_opts() -> argparse.ArgumentParser:
    opts = argparse.ArgumentParser(add_help=False)
    opts.add_argument("--workspace", dest="graph_workspace", type=Path, default=argparse.SUPPRESS)
    opts.add_argument("--owner", dest="graph_owner", type=Path, default=argparse.SUPPRESS)
    opts.add_argument("--json", dest="graph_json", action=argparse.BooleanOptionalAction, default=argparse.SUPPRESS)
    return opts


def register_parser(parser: argparse.ArgumentParser) -> None:
    """Register `synth-code graph <subcommand>` arguments and subparsers."""
    leaf = _leaf_opts()
    parser.add_argument("--workspace", dest="graph_workspace", type=Path, default=None, help="Local notebook workspace")
    parser.add_argument("--owner", dest="graph_owner", type=Path, default=None, help="Private 0700 owner store dir")
    parser.add_argument("--json", dest="graph_json", action=argparse.BooleanOptionalAction, default=True, help="JSON output")
    sub = parser.add_subparsers(dest="graph_action", required=True)

    sub.add_parser("init", parents=[leaf], help="Initialize a local notebook + graph workspace").add_argument("--title", default=None)
    sub.add_parser("status", parents=[leaf], help="Show graph status and Chautauqua Lite summary")

    p_node = sub.add_parser("node", parents=[leaf], help="List, show, or stage typed graph nodes")
    node_sub = p_node.add_subparsers(dest="graph_node_action", required=True)
    n_list = node_sub.add_parser("list", parents=[leaf], help="List graph nodes")
    n_list.add_argument("--kind", choices=(*GRAPH_NODE_KINDS, "proof", "page", "question", "assumption", "thread"))
    n_list.add_argument("--staged", action="store_true")
    node_sub.add_parser("show", parents=[leaf], help="Show one node").add_argument("node_id")
    n_add = node_sub.add_parser("add", parents=[leaf], help="Stage a typed graph node")
    n_add.add_argument("--kind", required=True, choices=GRAPH_NODE_KINDS)
    n_add.add_argument("--title", required=True)
    n_add.add_argument("--id", dest="node_id", default=None)
    n_add.add_argument("--summary", default="")
    n_add.add_argument("--lean", default=None)
    n_add.add_argument("--experiment", default=None)
    n_add.add_argument("--paper", default=None)
    n_add.add_argument("--tag", dest="tags", action="append", default=[])
    n_upd = node_sub.add_parser("update", parents=[leaf], help="Stage node update")
    n_upd.add_argument("node_id")
    for flag in ("--title", "--summary", "--lean", "--experiment", "--paper"):
        n_upd.add_argument(flag, default=None)
    n_upd.add_argument("--tag", dest="tags", action="append", default=None)
    n_remove = node_sub.add_parser("remove", parents=[leaf], help="Stage node removal")
    n_remove.add_argument("node_id")
    for mutation in (n_add, n_upd, n_remove):
        mutation.add_argument("--expected-revision")
        mutation.add_argument("--idempotency-key")

    p_edge = sub.add_parser("edge", parents=[leaf], help="List or stage typed directed edges")
    edge_sub = p_edge.add_subparsers(dest="graph_edge_action", required=True)
    e_list = edge_sub.add_parser("list", parents=[leaf], help="List graph edges")
    e_list.add_argument("--kind", choices=(*GRAPH_EDGE_KINDS, "wikilink", "block_ref", "contradicts", "stale_dependency"))
    e_list.add_argument("--node", dest="edge_node", default=None)
    for verb in ("add", "remove"):
        ep = edge_sub.add_parser(verb, parents=[leaf], help=f"Stage edge {verb}")
        ep.add_argument("--expected-revision")
        ep.add_argument("--idempotency-key")
        if verb == "add":
            ep.add_argument("--reason")
            ep.add_argument("--source-passage")
            ep.add_argument("--target-passage")
        else:
            ep.add_argument("--assertion-id")
        ep.add_argument("source")
        ep.add_argument("target")
        ep.add_argument("--kind", required=True, choices=GRAPH_EDGE_KINDS)

    sub.add_parser("diff", parents=[leaf], help="Show structured JSON diff of staged mutations").add_argument("--staged", action="store_true")
    commit = sub.add_parser("commit", parents=[leaf], help="Commit staged graph mutations")
    commit.add_argument("-m", "--message", required=True)
    commit.add_argument("--expected-proposals")
    commit.add_argument("--review-legacy-revision", help="Accept v0.0.8 proposals at the project revision shown by graph diff. Requires --expected-proposals.")
    neighborhood = sub.add_parser("neighborhood", parents=[leaf], help="Read one grant-scoped notebook selection")
    neighborhood.add_argument("operation", choices=("search", "backlinks", "outgoing", "inspect"))
    neighborhood.add_argument("selection")
    neighborhood.add_argument("--grant-id", required=True)
    neighborhood.add_argument("--agent-id", required=True)
    neighborhood.add_argument("--limit", type=int, default=50)
    neighborhood.add_argument("--hop-depth", type=int, default=1, help="Traversal depth for links and inspection")
    sub.add_parser("drop", parents=[leaf], help="Forget all staged graph mutations")
    p_ui = sub.add_parser("ui", parents=[leaf], help="Emit Graph panel launch descriptor JSON")
    p_ui.add_argument("--open", dest="open_gui", action="store_true")
    p_ui.add_argument("--node", dest="focus_node_id", default=None)


def dispatch(args: Mapping[str, Any]) -> dict[str, Any]:
    """Execute one parsed `synth-code graph` command and return its JSON payload."""
    workspace = Path(args.get("graph_workspace") or args.get("workspace") or Path.cwd())
    explicit_owner = Path(args["graph_owner"]) if args.get("graph_owner") is not None else None
    action = args.get("graph_action")
    if action == "init":
        return init_workspace(workspace, title=args.get("title"), owner=explicit_owner)
    try:
        project = NotebookProject.open(workspace.expanduser().absolute())
    except ProjectError as exc:
        raise GraphCLIError(str(exc.code), f"notebook workspace not initialized or invalid: {exc}") from exc
    owner = resolve_owner_dir(project.root, explicit_owner, create=True)
    if action == "neighborhood":
        from . import notebook_neighborhood

        operation = args["operation"]
        field = {"inspect":"node_id","search":"query", "backlinks":"target", "outgoing":"source"}[operation]
        params = {field: args["selection"], "agent_id": args["agent_id"], "grant_id": args["grant_id"],
                  "limit": args.get("limit", 50), "hop_depth": args.get("hop_depth", 1)}
        try:
            return notebook_neighborhood.handle(project, owner, operation, params)
        except ValueError as exc:
            raise GraphCLIError("neighborhood_unavailable", "notebook selection unavailable") from exc
    fences = {"expected_revision": args.get("expected_revision"), "idempotency_key": args.get("idempotency_key")}
    if action == "status":
        return graph_status(project, owner)
    if action == "diff":
        return compute_diff(project, owner)
    if action == "commit":
        return commit_staged(
            project, owner, str(args.get("message") or ""),
            expected_proposals=args.get("expected_proposals"),
            review_legacy_revision=args.get("review_legacy_revision"),
        )
    if action == "drop":
        return drop_staged(project, owner)
    if action == "ui":
        return ui_descriptor(project, focus_node_id=args.get("focus_node_id"), open_gui=bool(args.get("open_gui")))
    if action == "node":
        sub = args.get("graph_node_action")
        if sub == "list":
            eff = effective_graph(project, owner, include_staged=True)
            items = sorted(
                (n for n in eff["nodes"].values() if (not args.get("kind") or n["kind"] == args["kind"]) and (not args.get("staged") or n.get("staged"))),
                key=lambda n: (n["kind"], n["id"]),
            )
            return {"schema": "synth.notebook-graph-nodes.v1", "project_id": eff["committed"]["project_id"], "count": len(items), "nodes": items}
        if sub == "show":
            return inspect_node(project, owner, str(args["node_id"]))
        if sub in {"add", "update", "remove"}:
            op = f"node_{sub}"
            raw = {
                "id": args.get("node_id"), "kind": args.get("kind"), "title": args.get("title"),
                "idempotency_key": args.get("idempotency_key"),
                "summary": args.get("summary"), "lean": args.get("lean"),
                "experiment": args.get("experiment"), "paper": args.get("paper"), "tags": args.get("tags"),
            }
            return stage_mutation(project, owner, op, normalize_mutation_payload(op, raw), actor=person.NOT_RECORDED, **fences)
    if action == "edge":
        sub = args.get("graph_edge_action")
        if sub == "list":
            eff = effective_graph(project, owner, include_staged=True)
            nid = _validate_node_id(args["edge_node"]) if args.get("edge_node") else None
            items = [e for e in eff["edges"] if (not args.get("kind") or e["kind"] == args["kind"]) and (not nid or e["source"] == nid or e["target"] == nid)]
            return {"schema": "synth.notebook-graph-edges.v1", "project_id": eff["committed"]["project_id"], "count": len(items), "edges": items}
        if sub in {"add", "remove"}:
            op = f"edge_{sub}"
            return stage_mutation(project, owner, op, normalize_mutation_payload(op, args),
                                  actor=person.NOT_RECORDED, **fences)
    raise GraphCLIError("unknown_action", f"unsupported graph action: {action!r}")


def run_cli(args: Mapping[str, Any]) -> int:
    """Run a parsed `synth-code graph` command and print machine-readable JSON to stdout."""
    print(json.dumps(dispatch(args), ensure_ascii=True, sort_keys=True))
    return 0
