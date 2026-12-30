"""Scoped, fail-closed MCP parity tools for Research Object Graph, Paper Trace, and Chautauqua Lite.

All 5 tools strictly revalidate owner-created grants via ``notebook_access`` before and after
execution. Read tools require ``read``; ``notebook_graph_mutate`` requires ``propose`` (or
``write``) and ONLY stages mutations into the private owner ``graph-stage.json``.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Any, Literal

from . import notebook_access as access
from . import notebook_chautauqua as chautauqua
from . import notebook_graph_cli as graph_cli
from . import notebook_graph_store as graph_store
from . import notebook_paper as paper
from . import notebook_paper_trace as paper_trace
from . import notebook_theory as theory
from .limits_python import LIMITS as PY_LIMITS
from .notebook_access_refusal import AccessKind
from .notebook_grant_binding import NotebookMCPError, NotebookMCPErrorCode, require_text
from .notebook_graph_shared import GraphShare
from .notebook_graph_visible import unlinked, visible_graph, visible_pins
from .notebook_project import NotebookProject, ProjectError
from .notebook_theory_source import TheoryError
from .notebook_tool_host import NotebookTool, ToolHost

__all__ = (
    "GRAPH_MCP_TOOLS",
    "GraphToolName",
    "graph_tools",
    "notebook_chautauqua_summary",
    "notebook_graph_inspect",
    "notebook_graph_mutate",
    "notebook_graph_status",
    "notebook_paper_trace",
)


class GraphToolName(StrEnum):
    STATUS = "notebook_graph_status"
    INSPECT = "notebook_graph_inspect"
    MUTATE = "notebook_graph_mutate"
    PAPER_TRACE = "notebook_paper_trace"
    CHAUTAUQUA_SUMMARY = "notebook_chautauqua_summary"


GRAPH_MCP_TOOLS: tuple[str, ...] = tuple(str(name) for name in GraphToolName)
_MAX_HOP_DEPTH = PY_LIMITS.neighborhood_hops
_WRITE_PERMS = frozenset({"propose", "write"})
_ACCESS_CODES = {
    AccessKind.PAUSED: NotebookMCPErrorCode.PAUSED,
    AccessKind.STALE: NotebookMCPErrorCode.STALE,
    AccessKind.LIMIT: NotebookMCPErrorCode.LIMIT,
    AccessKind.INVALID: NotebookMCPErrorCode.INVALID,
    AccessKind.DENIED: NotebookMCPErrorCode.DENIED,
}
_GRAPH_CODES = {
    "unknown_node": NotebookMCPErrorCode.UNAVAILABLE,
    "unknown_edge": NotebookMCPErrorCode.UNAVAILABLE,
    "commit_conflict": NotebookMCPErrorCode.CONFLICT,
    "stage_limit": NotebookMCPErrorCode.LIMIT,
    "unsafe_owner_dir": NotebookMCPErrorCode.DENIED,
    "readonly_derived_node": NotebookMCPErrorCode.DENIED,
}


def _translate_access(exc: access.AccessError) -> NotebookMCPError:
    return NotebookMCPError(_ACCESS_CODES[exc.kind], str(exc))


def _translate_graph(exc: graph_store.GraphCLIError) -> NotebookMCPError:
    return NotebookMCPError(_GRAPH_CODES.get(exc.code, NotebookMCPErrorCode.INVALID), str(exc))


def _verify_grant(
    project: NotebookProject, owner: Path, grant_id: str, agent_id: str, *, require_write: bool = False
) -> dict[str, Any]:
    require_text(grant_id, "grant_id", maximum=256)
    require_text(agent_id, "agent_id", maximum=256)
    try:
        grants = access.handle(project, owner, "grant/list", {})["grants"]
        task = access.handle(project, owner, "task/status", {"agent_id": agent_id})
    except access.AccessError as exc:
        raise _translate_access(exc) from exc
    except ProjectError as exc:
        raise NotebookMCPError(NotebookMCPErrorCode.UNAVAILABLE, str(exc)) from exc

    matched = next((g for g in grants if g["grant_id"] == grant_id and g["agent_id"] == agent_id), None)
    if matched is None:
        raise NotebookMCPError(NotebookMCPErrorCode.UNGRANTED, "no active owner grant matches")
    if matched["revoked"] or matched["expires"] <= time.time():
        raise NotebookMCPError(NotebookMCPErrorCode.REVOKED, "notebook grant revoked or expired")
    if task.get("paused"):
        raise NotebookMCPError(NotebookMCPErrorCode.PAUSED, "notebook agent is paused")
    perms = frozenset(matched["permissions"])
    if require_write and not (perms & _WRITE_PERMS):
        raise NotebookMCPError(NotebookMCPErrorCode.DENIED, "write/propose grant permission required")
    if not require_write and "read" not in perms:
        raise NotebookMCPError(NotebookMCPErrorCode.DENIED, "read grant permission required")
    return matched


def _require_read_target(
    project: NotebookProject, owner: Path, agent_id: str, grant_id: str, target: str
) -> dict[str, Any]:
    try:
        return access.handle(
            project, owner, "agent/read", {"agent_id": agent_id, "grant_id": grant_id, "target": target}
        )
    except access.AccessError as exc:
        raise _translate_access(exc) from exc
    except ProjectError as exc:
        raise NotebookMCPError(NotebookMCPErrorCode.UNAVAILABLE, str(exc)) from exc


def _share(project: NotebookProject, owner: Path, grant: Mapping[str, Any]) -> tuple[GraphShare, dict[str, Any]]:
    """What GRANT shares, and the graph with every proposed change."""
    try:
        eff = graph_store.effective_graph(project, owner, include_staged=True)
    except graph_store.GraphCLIError as exc:
        raise _translate_graph(exc) from exc
    return GraphShare.new(grant, eff["stage"], eff["committed"]), eff


def notebook_graph_status(
    project: NotebookProject, grant_id: str, agent_id: str, *, owner: Path
) -> dict[str, Any]:
    """Read-only graph status, Chautauqua Lite floor summary, and staged mutation counts."""
    grant = _verify_grant(project, owner, grant_id, agent_id)
    share, _ = _share(project, owner, grant)
    try:
        status = graph_cli.graph_status(project, owner)
        eff = graph_store.effective_graph(project, owner, include_staged=False)
    except graph_store.GraphCLIError as exc:
        raise _translate_graph(exc) from exc
    eff = visible_graph(eff, share, grant_id, visible_pins(project,share))
    own = [item for item in eff["stage"]["mutations"] if item.get("grant_id") == grant_id]
    _verify_grant(project, owner, grant_id, agent_id)
    return {
        "grant_id": grant_id, "project_id": status["project_id"], "project_revision": status["project_revision"],
        "head_commit": status["head_commit"], **share.counts(eff, graph_store.GRAPH_NODE_KINDS),
        "unlinked": unlinked(eff, 50),
        "staged": {"count": len(own), "has_changes": bool(own)}, "chautauqua": share.overview(status["chautauqua"]),
    }


def _verify_node_read_target(
    project: NotebookProject, owner: Path, agent_id: str, grant_id: str, rec: Mapping[str, Any]
) -> None:
    if rec.get("origin") != "explicit":
        if rec.get("kind") in {"page", "thread"}:
            raise NotebookMCPError(NotebookMCPErrorCode.DENIED, "node outside grant scope")
        if isinstance(rec.get("block_id"), str):
            _require_read_target(project, owner, agent_id, grant_id, rec["block_id"])
        if isinstance(rec.get("file_path"), str):
            _require_read_target(project, owner, agent_id, grant_id, rec["file_path"])


def notebook_graph_inspect(
    project: NotebookProject,
    grant_id: str,
    agent_id: str,
    node_id: str,
    *,
    owner: Path,
    include_staged: bool = True,
    limit: int = 50,
    hop_depth: int = 1,
) -> dict[str, Any]:
    """Inspect one authorized graph node, its bounded multi-hop neighbors, and linked evidence/Chautauqua state."""
    grant = _verify_grant(project, owner, grant_id, agent_id)
    if type(limit) is not int or not 1 <= limit <= 50:
        raise NotebookMCPError(NotebookMCPErrorCode.INVALID, "invalid neighborhood limit")
    if type(hop_depth) is not int or not 1 <= hop_depth <= _MAX_HOP_DEPTH:
        raise NotebookMCPError(NotebookMCPErrorCode.INVALID, "invalid neighborhood hop_depth")
    granted_targets = frozenset(grant["targets"])
    clean_id = require_text(node_id, "node_id", maximum=128)
    share, eff = _share(project, owner, grant)
    if not include_staged:
        eff = graph_store.effective_graph(project, owner, include_staged=False)

    if clean_id not in eff["explicit"]["nodes"]:
        if clean_id.startswith(("page:", "thread:")):
            raise NotebookMCPError(NotebookMCPErrorCode.DENIED, "node outside grant scope")
        if clean_id.startswith("block:"):
            _require_read_target(project, owner, agent_id, grant_id, clean_id.removeprefix("block:"))
        elif clean_id.startswith("proof:"):
            _require_read_target(project, owner, agent_id, grant_id, clean_id.removeprefix("proof:").partition("#")[0])
        elif clean_id.startswith(("paper:", "experiment:")):
            _require_read_target(project, owner, agent_id, grant_id, clean_id.partition(":")[2])

    pins = visible_pins(project, share)
    eff = visible_graph(eff, share, grant_id, pins)
    node = eff["nodes"].get(clean_id)
    if node is None or (node["origin"] == "explicit" and not share.node(node)):
        raise NotebookMCPError(NotebookMCPErrorCode.UNAVAILABLE, f"unknown node: {clean_id}")
    _verify_node_read_target(project, owner, agent_id, grant_id, node)

    visible_ids = {nid for nid, rec in eff["nodes"].items() if share.node(rec)} | {clean_id}
    outgoing: list[dict[str, Any]] = []
    incoming: list[dict[str, Any]] = []
    seen_out: set[tuple[str, str, str, str]] = set()
    seen_in: set[tuple[str, str, str, str]] = set()
    neighbor_hops: dict[str, int] = {}
    visited = {clean_id}
    frontier = [clean_id]

    for depth in range(1, hop_depth + 1):
        if not frontier:
            break
        # Enforce active grant verification BEFORE expanding, counting, or ranking each hop.
        live_grant = _verify_grant(project, owner, grant_id, agent_id)
        live_targets = frozenset(live_grant["targets"])
        if live_targets != granted_targets:
            granted_targets = live_targets
            live_share = GraphShare.new(live_grant, eff["stage"], eff["committed"])
            visible_ids = {nid for nid, rec in eff["nodes"].items() if live_share.node(rec)}
            if clean_id in eff["nodes"] and live_share.node(eff["nodes"][clean_id]):
                visible_ids.add(clean_id)
            else:
                raise NotebookMCPError(NotebookMCPErrorCode.DENIED, "node outside grant scope")
            frontier = [nid for nid in frontier if nid in visible_ids]
            if not frontier:
                break

        frontier_set = set(frontier)
        hop_out: list[dict[str, Any]] = []
        for edge in eff["edges"]:
            if len(outgoing) + len(hop_out) >= limit:
                break
            key = (edge["id"], edge["source"], edge["target"], edge["kind"])
            if edge["source"] in frontier_set and edge["target"] in visible_ids and key not in seen_out:
                hop_out.append(edge)
                seen_out.add(key)

        hop_in: list[dict[str, Any]] = []
        for edge in eff["edges"]:
            if len(incoming) + len(hop_in) >= limit:
                break
            key = (edge["id"], edge["source"], edge["target"], edge["kind"])
            if edge["target"] in frontier_set and edge["source"] in visible_ids and key not in seen_in:
                hop_in.append(edge)
                seen_in.add(key)

        candidate_ids = sorted(
            ({e["target"] for e in hop_out} | {e["source"] for e in hop_in}) - visited
        )
        next_frontier: list[str] = []
        for nid in candidate_ids:
            if nid not in eff["nodes"]:
                continue
            _verify_node_read_target(project, owner, agent_id, grant_id, eff["nodes"][nid])
            neighbor_hops[nid] = depth
            visited.add(nid)
            next_frontier.append(nid)

        outgoing.extend(hop_out)
        incoming.extend(hop_in)
        frontier = next_frontier

    if hop_depth == 1:
        neighbors = [
            {"id": nid, "kind": eff["nodes"][nid]["kind"], "title": eff["nodes"][nid]["title"]}
            for nid in sorted(neighbor_hops)
            if nid in eff["nodes"]
        ]
    else:
        neighbors = [
            {
                "id": nid,
                "kind": eff["nodes"][nid]["kind"],
                "title": eff["nodes"][nid]["title"],
                "hop": neighbor_hops[nid],
            }
            for nid in sorted(neighbor_hops, key=lambda item: (neighbor_hops[item], item))
            if nid in eff["nodes"]
        ]

    linked_evidence: list[dict[str, Any]] = []
    block_id = node.get("block_id")
    if isinstance(block_id, str) and block_id in granted_targets:
        for pin in pins.values():
            if len(linked_evidence) == limit:
                break
            if (
                not pin.withdrawn
                and (pin.block_id == block_id or block_id in pin.affected_blocks)
                and share.pin(pin.revision, pin.source_path)
            ):
                linked_evidence.append({
                    "evidence_id": pin.evidence_id, "revision": pin.revision, "kind": pin.kind,
                    "source_path": pin.source_path, "locator": pin.locator, "outcome": pin.outcome,
                })

    chautauqua_info: dict[str, Any] | None = None
    lean_file, lean_name = graph_store.lean_place(node)
    if isinstance(lean_file, str) and lean_file.endswith(".lean") and isinstance(lean_name, str) and lean_file in granted_targets:
        _require_read_target(project, owner, agent_id, grant_id, lean_file)
        snap = project.read()
        chautauqua_info = share.proof(chautauqua.chautauqua_summary(
            project, owner, snap, theory._project_receipts(owner, snap.project_id), file=lean_file, name=lean_name
        ))

    snapshot = project.read()
    if snapshot.revision != eff["derived"]["stats"]["revision"] or visible_pins(project, share) != pins:
        raise NotebookMCPError(NotebookMCPErrorCode.STALE, "graph changed during inspection")
    _verify_grant(project, owner, grant_id, agent_id)
    return {
        "project_id": snapshot.project_id, "project_revision": snapshot.revision, "grant_id": grant_id,
        "hop_depth": hop_depth,
        "node": node, "incoming": incoming, "outgoing": outgoing,
        "neighbors": neighbors, "linked_evidence": linked_evidence, "chautauqua": chautauqua_info,
    }


def notebook_graph_mutate(
    project: NotebookProject, grant_id: str, agent_id: str, action: str, payload: Mapping[str, Any], *, owner: Path
) -> dict[str, Any]:
    """Stage a typed node or edge mutation without altering committed graph state (write/propose grant)."""
    grant = _verify_grant(project, owner, grant_id, agent_id, require_write=True)
    clean_action = require_text(action, "action", maximum=64)
    if not isinstance(payload, Mapping):
        raise NotebookMCPError(NotebookMCPErrorCode.INVALID, "payload must be a mapping")
    try:
        if "expected_revision" in payload and not isinstance(payload["expected_revision"], str):
            raise NotebookMCPError(NotebookMCPErrorCode.INVALID, "expected_revision must be a string")
        norm = graph_store.normalize_mutation_payload(clean_action, payload)
        share, eff = _share(project, owner, grant)
        named = (norm["source"], norm["target"]) if clean_action.startswith("edge_") else (norm["id"],)
        for name in named if clean_action != "node_add" else ():
            node = eff["nodes"].get(name)
            if node is None or not share.node(node):
                raise NotebookMCPError(NotebookMCPErrorCode.UNAVAILABLE, f"unknown node: {name}")
        if clean_action == "node_remove" and not all(
            share.node(eff["nodes"][end]) for edge in eff["edges"] if norm["id"] in (edge["source"], edge["target"])
            for end in (edge["source"], edge["target"]) if end in eff["nodes"]
        ):
            # Its links would go with it, and not all of them were shared.
            raise NotebookMCPError(NotebookMCPErrorCode.UNAVAILABLE, f"only the owner removes this node: {norm['id']}")
        receipt = graph_store.stage_mutation(
            project, owner, clean_action, norm, actor=f"agent:{agent_id}", grant_id=grant_id,
            expected_revision=payload.get("expected_revision", grant["revision"]),
            expected_head=eff["committed"]["head_commit"] or "initial",
            expected_proposals=graph_store.proposal_digest(
                eff["committed"]["project_id"], eff["committed"]["head_commit"], eff["stage"]["mutations"]
            ),
            idempotency_key=payload.get("idempotency_key"),
        )
    except graph_store.GraphCLIError as exc:
        raise _translate_graph(exc) from exc
    _verify_grant(project, owner, grant_id, agent_id, require_write=True)
    own = sum(item.get("grant_id") == grant_id for item in eff["stage"]["mutations"])
    if receipt["staged"] and all(item["mutation_id"] != receipt["mutation"]["mutation_id"] for item in eff["stage"]["mutations"]):
        own += 1
    # The owner review digest and aggregate counts also cover unrelated private proposals.
    receipt = {name: value for name, value in receipt.items()
               if name not in {"diff_counts", "stage_sha256", "proposal_digest"}}
    return {**receipt, "staged_count": own, "grant_id": grant_id, "agent_id": agent_id, "review_required": receipt["staged"], "commit_required": receipt["staged"]}


def notebook_paper_trace(
    project: NotebookProject,
    grant_id: str,
    agent_id: str,
    *,
    owner: Path,
    tex_path: str | None = None,
    line: int | None = None,
    claim_id: str | None = None,
    radius: int = 8,
) -> dict[str, Any]:
    """Read-only trace from a `.tex` file/line or claim ID to evidence, Chautauqua, and experiments."""
    grant = _verify_grant(project, owner, grant_id, agent_id)
    granted_targets = frozenset(grant["targets"])
    snapshot = project.read()
    has_tex = tex_path is not None or line is not None
    if has_tex == (claim_id is not None):
        raise NotebookMCPError(NotebookMCPErrorCode.INVALID, "pass either (tex_path, line) or claim_id")

    receipts = theory._project_receipts(owner, snapshot.project_id)
    share, eff = _share(project, owner, grant)
    eff = visible_graph(eff,share,grant_id,visible_pins(project,share))
    if has_tex:
        clean_tex = require_text(tex_path, "tex_path", maximum=1024)
        if type(line) is not int or line < 1 or type(radius) is not int or not 0 <= radius <= 64:
            raise NotebookMCPError(NotebookMCPErrorCode.INVALID, "invalid trace line or radius")
        _require_read_target(project, owner, agent_id, grant_id, clean_tex)
        try:
            report = paper_trace.trace_evidence(project, owner, {"tex_path": clean_tex, "line": line, "radius": radius})
        except paper.PaperError as exc:
            raise NotebookMCPError(NotebookMCPErrorCode.INVALID, str(exc)) from exc
        ch_decls: dict[str, Any] = {}
        report = share.trace(report)
        for item in report["traces"]:
            detail = item["detail"]
            if item["kind"] == "lean" and detail:
                lfile, lname = detail["file"], detail["declaration"]
                detail["chautauqua"] = ch_decls[f"{lfile}::{lname}"] = share.proof(
                    chautauqua.chautauqua_summary(project, owner, snapshot, receipts, file=lfile, name=lname))
        _verify_grant(project, owner, grant_id, agent_id)
        return {
            "project_id": snapshot.project_id, "project_revision": snapshot.revision, "grant_id": grant_id,
            "mode": "tex", **report, "chautauqua": ch_decls,
        }

    clean_claim = require_text(claim_id, "claim_id", maximum=256)
    block_id = clean_claim.removeprefix("block:")
    all_block_ids = {b.id for p in snapshot.pages for b in p.blocks}
    node: dict[str, Any] | None = None
    if block_id in all_block_ids:
        _require_read_target(project, owner, agent_id, grant_id, block_id)
        node = eff["nodes"].get(f"block:{block_id}")
    elif clean_claim in eff["nodes"] and share.node(eff["nodes"][clean_claim]):
        node = eff["nodes"][clean_claim]
        if isinstance(node.get("block_id"), str):
            _require_read_target(project, owner, agent_id, grant_id, node["block_id"])
            block_id = node["block_id"]
    else:
        raise NotebookMCPError(NotebookMCPErrorCode.UNAVAILABLE, f"unknown claim_id: {clean_claim}")

    evidence_items, experiment_items, ch_items, tex_traces = [], [], {}, []
    for pin in visible_pins(project,share).values():
        if (not pin.withdrawn and (pin.block_id == block_id or block_id in pin.affected_blocks)
                and share.pin(pin.revision, pin.source_path)):
            item = {
                "evidence_id": pin.evidence_id, "revision": pin.revision, "kind": pin.kind,
                "source_path": pin.source_path, "locator": pin.locator, "run_id": pin.run_id, "outcome": pin.outcome,
            }
            evidence_items.append(item)
            if pin.kind == "experiment":
                experiment_items.append(item)

    if node is not None:
        nk = node["id"]
        nbr_ids = sorted({e["target"] if e["source"] == nk else e["source"] for e in eff["edges"] if e["source"] == nk or e["target"] == nk})
        for nid in nbr_ids:
            nbr = eff["nodes"].get(nid)
            if nbr is None or not share.node(nbr):
                continue
            links = nbr.get("links") or {}
            lfile, lname = graph_store.lean_place(nbr)
            if isinstance(lfile, str) and lfile.endswith(".lean") and isinstance(lname, str) and lfile in granted_targets:
                ch_items[f"{lfile}::{lname}"] = share.proof(
                    chautauqua.chautauqua_summary(project, owner, snapshot, receipts, file=lfile, name=lname))
            if nbr.get("kind") == "experiment":
                experiment_items.append({"node_id": nid, "title": nbr["title"], "links": links})
            paper_ref = links.get("paper")
            pfile = paper_ref.get("file") if isinstance(paper_ref, dict) else nbr.get("file_path")
            pline = paper_ref.get("line", 1) if isinstance(paper_ref, dict) else (nbr.get("line") or 1)
            if isinstance(pfile, str) and pfile.endswith(".tex") and pfile in granted_targets:
                try:
                    tex_traces.append(share.trace(
                        paper_trace.trace_evidence(project, owner, {"tex_path": pfile, "line": int(pline)})))
                except paper.PaperError:
                    pass

    _verify_grant(project, owner, grant_id, agent_id)
    return {
        "project_id": snapshot.project_id, "project_revision": snapshot.revision, "grant_id": grant_id,
        "mode": "claim", "claim_id": clean_claim, "node": node,
        "evidence": evidence_items, "experiments": experiment_items, "chautauqua": ch_items, "paper_traces": tex_traces,
    }


def notebook_chautauqua_summary(
    project: NotebookProject, grant_id: str, agent_id: str, file: str, name: str, *, owner: Path, block_id: str | None = None
) -> dict[str, Any]:
    """Read-only Chautauqua Lite lock state, weakest-dependency floor, and adversarial checks."""
    grant = _verify_grant(project, owner, grant_id, agent_id)
    clean_file, clean_name = require_text(file, "file", maximum=1024), require_text(name, "name", maximum=256)
    _require_read_target(project, owner, agent_id, grant_id, clean_file)
    params: dict[str, Any] = {"file": clean_file, "name": clean_name}
    if block_id is not None:
        clean_block = require_text(block_id, "block_id", maximum=256)
        _require_read_target(project, owner, agent_id, grant_id, clean_block)
        params["block_id"] = clean_block
    snapshot = project.read()
    try:
        summary = theory.handle(project, owner, "chautauqua_summary", params)
    except TheoryError as exc:
        raise NotebookMCPError(NotebookMCPErrorCode.INVALID, str(exc)) from exc
    _verify_grant(project, owner, grant_id, agent_id)
    return {"project_id": snapshot.project_id, "project_revision": snapshot.revision, "grant_id": grant_id,
            **_share(project, owner, grant)[0].proof(summary)}


_Mutation = Literal["node_add", "node_update", "node_remove", "edge_add", "edge_remove"]

# Desktop reads the graph without an MCP host. Only the CLI builds JSON Schema.
try:
    from pydantic import BaseModel, Field
except ModuleNotFoundError as exc:
    if exc.name != "pydantic":
        raise
    MutationPayload = dict
else:
    _NodeId = Annotated[str, Field(min_length=1, max_length=128)]
    _Reference = Annotated[str, Field(min_length=1, max_length=512)]
    _Passage = Annotated[str, Field(min_length=1, max_length=1024)]

    class MutationPayload(BaseModel, extra="forbid"):
        """Node adds need kind and title. Edges need source, target and kind. Passages require a reason."""

        id: _NodeId | None = None
        kind: _NodeId | None = None
        title: _Reference | None = None
        summary: Annotated[str, Field(max_length=4000)] | None = None
        tags: Annotated[list[Annotated[str, Field(max_length=64)]], Field(max_length=32)] | None = None
        lean: _Reference | None = None
        experiment: _Reference | None = None
        paper: _Reference | None = None
        links: Annotated[dict[Literal["lean", "experiment", "paper"], _Reference | dict[str, Any]], Field(max_length=3)] | None = None
        source: _NodeId | None = None
        target: _NodeId | None = None
        assertion_id: _NodeId | None = None
        reason: _Passage | None = None
        source_passage: _Passage | None = None
        target_passage: _Passage | None = None
        expected_revision: _NodeId | None = None
        idempotency_key: _NodeId | None = None



def graph_tools(host: ToolHost, permissions: frozenset[str]) -> tuple[NotebookTool, ...]:
    """ToolSource registering the 5 scoped graph/trace/Chautauqua MCP tools."""
    b, _run = host.binding, host.run

    def _status() -> dict[str, Any]:
        """Read-only graph status, Chautauqua Lite floor summary, and staged change counts."""
        return _run(lambda p: notebook_graph_status(p, b.grant_id, b.agent_id, owner=b.owner))

    def _inspect(
        node_id: _NodeId,
        include_staged: bool = True,
        limit: Annotated[int, Field(strict=True, ge=1, le=PY_LIMITS.neighborhood_results)] = PY_LIMITS.neighborhood_results,
        hop_depth: Annotated[int, Field(strict=True, ge=1, le=_MAX_HOP_DEPTH)] = 1,
    ) -> dict[str, Any]:
        """Inspect one graph node, its in/out neighbors, linked evidence, and Chautauqua Lite state."""
        return _run(
            lambda p: notebook_graph_inspect(
                p,
                b.grant_id,
                b.agent_id,
                node_id,
                owner=b.owner,
                include_staged=include_staged,
                limit=limit,
                hop_depth=hop_depth,
            )
        )

    def _mutate(action: _Mutation, payload: MutationPayload) -> dict[str, Any]:
        """Stage a node or edge mutation into the owner review stage without modifying committed state."""
        data = payload if isinstance(payload, Mapping) else payload.model_dump(exclude_unset=True)
        return _run(lambda p: notebook_graph_mutate(p, b.grant_id, b.agent_id, action, data, owner=b.owner))

    def _paper_trace(
        tex_path: _Passage | None = None,
        line: Annotated[int, Field(strict=True, ge=1)] | None = None,
        claim_id: Annotated[str, Field(min_length=1, max_length=256)] | None = None,
        radius: Annotated[int, Field(strict=True, ge=0, le=64)] = 8,
    ) -> dict[str, Any]:
        """Trace a .tex file/line or claim ID to linked evidence, Chautauqua declarations, and experiments."""
        return _run(lambda p: notebook_paper_trace(p, b.grant_id, b.agent_id, owner=b.owner, tex_path=tex_path, line=line, claim_id=claim_id, radius=radius))

    def _chautauqua(
        file: _Passage, name: Annotated[str, Field(min_length=1, max_length=256)],
        block_id: Annotated[str, Field(min_length=1, max_length=256)] | None = None,
    ) -> dict[str, Any]:
        """Read-only Chautauqua Lite lock state, weakest-dependency floor, and adversarial checks."""
        return _run(lambda p: notebook_chautauqua_summary(p, b.grant_id, b.agent_id, file, name, owner=b.owner, block_id=block_id))

    specs = (
        (GraphToolName.STATUS, _status, True, "read" in permissions),
        (GraphToolName.INSPECT, _inspect, True, "read" in permissions),
        (GraphToolName.MUTATE, _mutate, False, bool(permissions & _WRITE_PERMS)),
        (GraphToolName.PAPER_TRACE, _paper_trace, True, "read" in permissions),
        (GraphToolName.CHAUTAUQUA_SUMMARY, _chautauqua, True, "read" in permissions),
    )
    return tuple(NotebookTool(str(name), fn, ro) for name, fn, ro, allowed in specs if allowed)
