"""Offline deterministic Research Object Graph builder and layout engine."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from . import notebook_evidence_ui as evidence_ui
from . import notebook_experiment as experiment
from . import notebook_files as files
from . import notebook_paper as paper
from . import notebook_threads as threads
from . import notebook_workspace as workspace
from .limits import LIMITS
from .notebook_graph_layout import bfs_hops, layout_clustered, layout_focused
from .notebook_graph_unlinked import (
    build_graph_summary,
    discover_unlinked_mentions,
    link_unlinked_mention,
)
from .notebook_limited import Limited, Part, first, last, limited_wire
from .notebook_links import LinkState, NotebookLinks
from .notebook_policy import PolicyError, _read_input
from .notebook_project import NotebookProject
from .notebook_theory_source import Declaration, TheoryError, declarations

__all__ = ("EDGE_KINDS", "NODE_KINDS", "GraphError", "backs", "build_graph", "handle")

NODE_KINDS: tuple[str, ...] = (
    "question", "claim", "assumption", "evidence", "experiment", "proof", "paper", "page", "thread",
)
EDGE_KINDS: tuple[str, ...] = (
    "wikilink", "block_ref", "supports", "contradicts", "depends_on", "cites", "stale_dependency",
)
_KIND_INDEX: dict[str, int] = {kind: idx for idx, kind in enumerate(NODE_KINDS)}
_KIND_LABELS: dict[str, str] = {
    "page": "Pages", "question": "Questions", "claim": "Claims", "assumption": "Assumptions",
    "evidence": "Evidence", "experiment": "Experiments", "proof": "Proofs",
    "paper": "Papers", "thread": "Threads",
}
_ALLOWED_PARAMS = frozenset({
    "kinds", "only_stale", "only_open", "only_orphans", "only_unbacked",
    "focus_node_id", "hop_depth", "max_nodes",
})
_BACKING_KINDS = frozenset({"evidence", "experiment", "proof", "theory"})
_CLAIM_KINDS = frozenset({"claim", "question"})
_MAX_NODES = LIMITS.notebook_graph_max_nodes
_MAX_EDGES = LIMITS.notebook_graph_max_edges
_MAX_SCAN_FILES = LIMITS.notebook_graph_max_scan_files
_MAX_SCAN_BYTES = LIMITS.notebook_graph_max_scan_bytes
_MAX_HOP_DEPTH = LIMITS.notebook_graph_max_hop_depth
_EV_REF = re.compile(r"(?<![a-zA-Z0-9_-])ev:([a-zA-Z0-9_-]{4,128})(?![a-zA-Z0-9_-])")
_TEX_DEP = re.compile(
    r"\\(?:input|include|bibliography|addbibresource)(?:\s*\[[^\]\n]*\])?\s*\{([^{}\n]+)\}"
)
_SORRY = re.compile(r"\bsorry\b")


class GraphError(ValueError):
    """Typed refusal for invalid graph query parameters or unsupported actions."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        super().__init__(f"{code}: {detail}")


@dataclass(slots=True)
class _NodeRec:
    id: str
    title: str
    kind: str
    stale: bool = False
    open_obligations: int = 0
    page_id: str | None = None
    block_id: str | None = None
    file_path: str | None = None
    declaration_name: str | None = None
    line: int | None = None
    evidence_revision: str | None = None
    thread_id: str | None = None


@dataclass(frozen=True, slots=True)
class _Query:
    kinds: frozenset[str] | None
    only_stale: bool
    only_open: bool
    only_orphans: bool
    only_unbacked: bool
    focus_node_id: str | None
    hop_depth: int | None
    max_nodes: int


def _parse_query(params: dict[str, Any] | None) -> _Query:
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise GraphError("invalid_params", "graph params must be an object")
    unknown = set(params) - _ALLOWED_PARAMS
    if unknown:
        raise GraphError("invalid_params", f"unexpected parameters: {sorted(unknown)}")

    raw_kinds = params.get("kinds")
    kinds: frozenset[str] | None = None
    if raw_kinds is not None:
        if not isinstance(raw_kinds, (list, tuple)):
            raise GraphError("invalid_kind", "kinds must be an array")
        parsed: list[str] = []
        for item in raw_kinds:
            if not isinstance(item, str) or item not in _KIND_INDEX:
                raise GraphError("invalid_kind", f"unsupported node kind: {item!r}")
            parsed.append(item)
        kinds = frozenset(parsed) if parsed else None

    for flag in ("only_stale", "only_open", "only_orphans", "only_unbacked"):
        if type(params.get(flag, False)) is not bool:
            raise GraphError("invalid_filter", f"{flag} must be boolean")
    only_stale = params.get("only_stale", False)
    only_open = params.get("only_open", False)
    only_orphans = params.get("only_orphans", False)
    only_unbacked = params.get("only_unbacked", False)

    focus_node_id = params.get("focus_node_id")
    if focus_node_id is not None and (
        not isinstance(focus_node_id, str) or not focus_node_id.strip() or len(focus_node_id) > 512
    ):
        raise GraphError("invalid_focus_node", "focus_node_id must be a non-empty string")

    raw_hop = params.get("hop_depth")
    if raw_hop is not None:
        if type(raw_hop) is not int or not 1 <= raw_hop <= _MAX_HOP_DEPTH:
            raise GraphError("invalid_hop_depth", "hop_depth must be an integer in 1..3")
        hop_depth: int | None = raw_hop
    else:
        hop_depth = 1 if focus_node_id is not None else None

    max_nodes = params.get("max_nodes", _MAX_NODES)
    if type(max_nodes) is not int or not 1 <= max_nodes <= _MAX_NODES:
        raise GraphError("invalid_limit", f"max_nodes must be an integer in 1..{_MAX_NODES}")

    return _Query(
        kinds=kinds, only_stale=only_stale, only_open=only_open,
        only_orphans=only_orphans, only_unbacked=only_unbacked,
        focus_node_id=focus_node_id, hop_depth=hop_depth, max_nodes=max_nodes,
    )


def _trim(text: str, maximum: int = 120) -> str:
    single = " ".join(text.split())
    if len(single) <= maximum:
        return single
    return single[: maximum - 1] + "…"


def _formal_correspondence_ok(pin: dict[str, Any]) -> bool:
    if pin.get("kind") != "formal":
        return True
    raw = pin.get("review", "")
    if not isinstance(raw, str) or not raw:
        return False
    try:
        parsed = json.loads(raw)
    except ValueError:
        return False
    return (
        isinstance(parsed, dict)
        and parsed.get("correspondence") == "agrees"
        and bool(parsed.get("author"))
        and bool(parsed.get("rationale"))
    )


def _obligations_count(meta: dict[str, Any]) -> int:
    count = 0
    question = meta.get("question")
    if isinstance(question, dict) and question.get("status", "open") == "open":
        count += 1
    proof_notes = meta.get("proof_notes")
    if isinstance(proof_notes, dict):
        obligations = proof_notes.get("obligations", "")
        if isinstance(obligations, str) and obligations.strip():
            count += sum(1 for line in obligations.splitlines() if line.strip())
    return count


def _latest_evidence(project: NotebookProject) -> list[dict[str, Any]]:
    if not (project.notebook_root / ".synth-evidence").is_dir():
        return []
    rows = evidence_ui.evidence_rows(project)
    latest: dict[str, dict[str, Any]] = {}
    for row in rows:
        if row.get("status") == "superseded":
            continue
        latest[row["evidence_id"]] = row
    return [pin for pin in latest.values() if not pin.get('withdrawn') and pin['status'] != 'withdrawn']


def _resolve_ev_token(token: str, pins: list[dict[str, Any]]) -> dict[str, Any] | None:
    exact = [
        pin for pin in pins if pin["evidence_id"] == token or pin["revision"] == token
    ]
    if len(exact) == 1:
        return exact[0]
    if len(exact) > 1:
        return None
    prefixed = [
        pin
        for pin in pins
        if pin["evidence_id"].startswith(token) or pin["revision"].startswith(token)
    ]
    return prefixed[0] if len(prefixed) == 1 else None


def _scan_files(
    project: NotebookProject,
    evidence_paths: set[str],
    nodes: dict[str, _NodeRec],
    edges: dict[tuple[str, str, str], None],
) -> tuple[dict[str, str], dict[tuple[str, str], Declaration], list[tuple[str, str]], bool]:
    file_node_by_path: dict[str, str] = {}
    lean_decls: dict[tuple[str, str], Declaration] = {}
    lean_module_to_node: dict[str, str] = {}
    lean_imports: list[tuple[str, tuple[str, ...]]] = []
    tex_texts: list[tuple[str, str]] = []
    is_code_folder = isinstance(project, workspace.CodeFolder)

    listed, listing_cut = files.inventory(project)
    paths, cut = first(listed, _MAX_SCAN_FILES, Part.PROJECT_FILES)
    complete = not listing_cut and cut is None
    bytes_left = _MAX_SCAN_BYTES
    for rel_path in paths:
        if bytes_left <= 0:
            complete = False
            break
        suffix = Path(rel_path).suffix.lower()
        if suffix not in {".lean", ".tex", ".bib", ".json", ".py"}:
            continue
        if suffix == ".py" and is_code_folder and rel_path not in evidence_paths:
            continue
        try:
            raw = _read_input(project.root, rel_path)
        except (PolicyError, OSError):
            complete = False
            continue
        bytes_left -= len(raw)

        if suffix == ".lean":
            module_name = rel_path.removesuffix(".lean").replace("/", ".")
            try:
                decls = declarations(rel_path, raw)
                decoded = raw.decode("utf-8", errors="replace")
            except TheoryError:
                decls = ()
                decoded = ""
            if decls:
                first_node = f"proof:{rel_path}#{decls[0].name}"
                file_node_by_path[rel_path] = first_node
                lean_module_to_node[module_name] = first_node
                lines = decoded.splitlines()
                for idx, decl in enumerate(decls):
                    end_line = decls[idx + 1].line - 1 if idx + 1 < len(decls) else len(lines)
                    body = "\n".join(lines[max(0, decl.line - 1) : end_line])
                    has_sorry = bool(_SORRY.search(body))
                    nid = f"proof:{rel_path}#{decl.name}"
                    nodes[nid] = _NodeRec(
                        id=nid, title=_trim(decl.name), kind="proof",
                        open_obligations=1 if has_sorry else 0,
                        file_path=rel_path, declaration_name=decl.name, line=decl.line,
                    )
                    lean_decls[(rel_path, decl.name)] = decl
                    if decl.dependencies:
                        lean_imports.append((nid, decl.dependencies))
            else:
                nid = f"proof:{rel_path}"
                nodes[nid] = _NodeRec(id=nid, title=_trim(rel_path), kind="proof", file_path=rel_path)
                file_node_by_path[rel_path] = nid
                lean_module_to_node[module_name] = nid
        elif suffix in {".tex", ".bib"}:
            nid = f"paper:{rel_path}"
            title = rel_path
            if suffix == ".tex":
                try:
                    decoded_tex = raw.decode("utf-8")
                except UnicodeDecodeError:
                    decoded_tex = None
                if decoded_tex is not None:
                    tex_texts.append((nid, decoded_tex))
                    try:
                        first_section = next(paper.section_titles(raw), None)
                    except paper.PaperError:
                        first_section = None
                    if first_section is not None:
                        title = f"{rel_path} · {first_section[1]}"
            nodes[nid] = _NodeRec(id=nid, title=_trim(title), kind="paper", file_path=rel_path, line=1)
            file_node_by_path[rel_path] = nid
        elif suffix == ".py" or (suffix == ".json" and experiment.is_comparison(raw)):
            nid = f"experiment:{rel_path}"
            nodes[nid] = _NodeRec(id=nid, title=_trim(rel_path), kind="experiment", file_path=rel_path)
            file_node_by_path[rel_path] = nid

    for nid, deps in lean_imports:
        for dep in deps:
            target = lean_module_to_node.get(dep)
            if target is not None and target != nid:
                edges[(nid, target, "depends_on")] = None

    return file_node_by_path, lean_decls, tex_texts, complete


def backs(kind: str, work: Mapping[str, Any], *, from_work: bool) -> bool:
    """Whether an edge of KIND between a claim and the node WORK backs the claim. FROM_WORK: the edge starts at WORK.

    Evidence against a claim, evidence that failed or decided nothing, an outdated check and a proof
    with a gap are linked to the claim, and do not back it.
    """
    if work["kind"] not in _BACKING_KINDS or kind in {"contradicts", "stale_dependency"}:
        return False
    if work["kind"] == "experiment":
        return True
    if from_work and kind == "depends_on":
        return False
    return not work.get("stale") and not work.get("open_obligations")


def _add_edge(
    edges: dict[tuple[str, str, str], None],
    nodes: dict[str, _NodeRec],
    source: str,
    target: str,
    kind: str,
) -> None:
    if source == target or source not in nodes or target not in nodes:
        return
    edges[(source, target, kind)] = None


def _node_payload(
    node: _NodeRec,
    degree: int,
    x: float,
    y: float,
    *,
    orphan: bool = False,
    unbacked: bool = False,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "id": node.id, "title": node.title, "kind": node.kind, "degree": degree,
        "stale": node.stale, "orphan": orphan, "unbacked": unbacked,
        "open_obligations": node.open_obligations,
        "page_id": node.page_id, "block_id": node.block_id, "x": x, "y": y,
    }
    for attr in ("file_path", "declaration_name", "line", "evidence_revision", "thread_id"):
        value = getattr(node, attr)
        if value is not None:
            entry[attr] = value
    return entry


def build_graph(
    project: NotebookProject,
    owner: Path | None = None,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a deterministic, bounded Research Object Graph with layout coordinates."""
    query = _parse_query(params)
    snapshot = project.read()
    links = NotebookLinks(snapshot)
    nodes: dict[str, _NodeRec] = {}
    edges: dict[tuple[str, str, str], None] = {}

    pins = _latest_evidence(project)
    evidence_paths = {
        path
        for pin in pins
        for path in (pin["source_path"], *(item[0] for item in pin.get("inputs", ())))
    }
    evidence_block_ids = {
        bid
        for pin in pins
        for bid in (pin["block_id"], *pin.get("affected_blocks", ()))
    }
    file_node_by_path, lean_decls, tex_texts, files_complete = _scan_files(project, evidence_paths, nodes, edges)

    block_ref_ids: set[str] = set()
    for block_id, outgoing in links._outgoing.items():
        for link in outgoing:
            if link.state == LinkState.RESOLVED and link.target is not None and link.kind != "page":
                block_ref_ids.add(block_id)
                if link.target.block_id is not None:
                    block_ref_ids.add(link.target.block_id)

    block_to_page: dict[str, str] = {}
    block_parent_meta: list[tuple[str, str, str | None]] = []
    block_decl_links: list[tuple[str, list[dict[str, Any]]]] = []

    for page in snapshot.pages:
        page_nid = f"page:{page.id}"
        nodes[page_nid] = _NodeRec(id=page_nid, title=_trim(page.title), kind="page", page_id=page.id)
        for block in page.blocks:
            block_to_page[block.id] = page.id
            meta = links._metadata.get(block.id, {})
            kind: str | None = None
            question = meta.get("question")
            if isinstance(question, dict):
                kind = "question"
            elif meta.get("kind") == "assumption" or bool(meta.get("assumption")):
                kind = "assumption"
            elif (
                block.id in evidence_block_ids
                or block.id in block_ref_ids
                or meta.get("kind") == "claim"
                or bool(meta.get("claim"))
                or bool(meta.get("proof_notes"))
                or bool(meta.get("declaration_links"))
            ):
                kind = "claim"
            if kind is None:
                continue
            bnid = f"block:{block.id}"
            nodes[bnid] = _NodeRec(
                id=bnid, title=_trim(block.text or block.id), kind=kind,
                open_obligations=_obligations_count(meta), page_id=page.id, block_id=block.id,
            )
            parent_id = meta.get("parent_id") if isinstance(meta.get("parent_id"), str) else None
            block_parent_meta.append((bnid, page_nid, parent_id))
            if isinstance(question, dict):
                raw_assumptions = question.get("assumptions", ())
                if isinstance(raw_assumptions, list):
                    for idx, text in enumerate(raw_assumptions):
                        if isinstance(text, str) and text.strip():
                            anid = f"assumption:{block.id}:{idx}"
                            nodes[anid] = _NodeRec(
                                id=anid, title=_trim(text), kind="assumption",
                                page_id=page.id, block_id=block.id,
                            )
                            _add_edge(edges, nodes, bnid, anid, "depends_on")
            raw_decl_links = meta.get("declaration_links")
            if isinstance(raw_decl_links, list) and raw_decl_links:
                block_decl_links.append((bnid, raw_decl_links))

    for bnid, page_nid, parent_id in block_parent_meta:
        parent_bnid = f"block:{parent_id}" if parent_id else None
        if parent_bnid is not None and parent_bnid in nodes:
            _add_edge(edges, nodes, bnid, parent_bnid, "depends_on")
        else:
            _add_edge(edges, nodes, bnid, page_nid, "depends_on")

    for bnid, decl_links in block_decl_links:
        owner_node = nodes[bnid]
        for entry in decl_links:
            if not isinstance(entry, dict):
                continue
            file_rel, decl_name = entry.get("file"), entry.get("name")
            if not isinstance(file_rel, str) or not isinstance(decl_name, str):
                continue
            pnid = f"proof:{file_rel}#{decl_name}"
            live = lean_decls.get((file_rel, decl_name))
            is_stale = (
                live is None
                or live.statement != entry.get("statement")
                or live.source_digest != entry.get("source_digest")
            )
            if pnid not in nodes:
                nodes[pnid] = _NodeRec(
                    id=pnid, title=_trim(decl_name), kind="proof",
                    stale=is_stale, open_obligations=1 if is_stale else 0,
                    file_path=file_rel, declaration_name=decl_name,
                    line=entry.get("line") if isinstance(entry.get("line"), int) else 1,
                )
            elif is_stale:
                nodes[pnid].stale = True
                nodes[pnid].open_obligations += 1
            if is_stale:
                owner_node.stale = True
                owner_node.open_obligations += 1
                _add_edge(edges, nodes, bnid, pnid, "stale_dependency")
            else:
                role = entry.get("role", "target")
                if role == "counterexample":
                    _add_edge(edges, nodes, pnid, bnid, "contradicts")
                elif role in {"target", "lemma", "witness", "definition"}:
                    _add_edge(edges, nodes, pnid, bnid, "supports")
                else:
                    _add_edge(edges, nodes, bnid, pnid, "depends_on")

    # Add wikilink & block_ref edges from NotebookLinks.
    for page in snapshot.pages:
        page_nid = f"page:{page.id}"
        for block in page.blocks:
            outgoing = links.links_from(block.id)
            if not outgoing:
                continue
            src_nid = f"block:{block.id}" if f"block:{block.id}" in nodes else page_nid
            for link in outgoing:
                if link.state != LinkState.RESOLVED or link.target is None:
                    continue
                if link.kind == "page":
                    _add_edge(edges, nodes, src_nid, f"page:{link.target.page_id}", "wikilink")
                elif link.target.block_id is not None:
                    _add_edge(edges, nodes, src_nid, f"block:{link.target.block_id}", "block_ref")

    # Add evidence nodes & supports / contradicts / depends_on / stale_dependency edges.
    for pin in pins:
        ev_nid = f"evidence:{pin['evidence_id']}"
        is_stale = pin["status"] in {"stale", "missing"}
        correspondence_ok = _formal_correspondence_ok(pin)
        is_inconclusive = pin["relation"] == "inconclusive"
        open_ob = (1 if is_stale else 0) + (0 if correspondence_ok else 1) + (1 if is_inconclusive else 0)
        anchor_bid = pin["block_id"]
        nodes[ev_nid] = _NodeRec(
            id=ev_nid,
            title=_trim(f"{pin['method']} · {pin['locator']}"),
            kind="evidence",
            stale=is_stale,
            open_obligations=open_ob,
            page_id=block_to_page.get(anchor_bid),
            block_id=anchor_bid if anchor_bid in block_to_page else None,
            file_path=pin["source_path"],
            evidence_revision=pin["revision"],
        )
        rel_edge = {
            "supporting": "supports", "contrary": "contradicts",
            "inconclusive": "depends_on", "failed": "depends_on",
        }.get(pin["relation"], "cites")
        for target_bid in dict.fromkeys((anchor_bid, *pin.get("affected_blocks", ()))):
            target_nid = f"block:{target_bid}"
            if target_nid in nodes:
                _add_edge(edges, nodes, ev_nid, target_nid, rel_edge)
                if is_stale:
                    nodes[target_nid].stale = True
                    nodes[target_nid].open_obligations += 1
                    _add_edge(edges, nodes, target_nid, ev_nid, "stale_dependency")
        src_path = pin["source_path"]
        exact_decl = f"proof:{src_path}#{pin['locator']}"
        src_node_id = (
            exact_decl
            if pin["kind"] == "formal" and exact_decl in nodes
            else file_node_by_path.get(src_path)
        )
        if src_node_id is None and pin["kind"] == "experiment":
            src_node_id = f"experiment:{src_path}"
            nodes[src_node_id] = _NodeRec(
                id=src_node_id, title=_trim(src_path), kind="experiment",
                stale=is_stale, file_path=src_path,
            )
            file_node_by_path[src_path] = src_node_id
        elif src_node_id is None and pin["kind"] == "formal" and src_path.endswith(".lean"):
            src_node_id = f"proof:{src_path}"
            nodes[src_node_id] = _NodeRec(
                id=src_node_id, title=_trim(src_path), kind="proof",
                stale=is_stale, file_path=src_path,
            )
            file_node_by_path[src_path] = src_node_id
        if src_node_id is not None:
            _add_edge(edges, nodes, ev_nid, src_node_id, "stale_dependency" if is_stale else "depends_on")
        for input_entry in pin.get("inputs", ()):
            input_path = input_entry[0] if isinstance(input_entry, (list, tuple)) else None
            if isinstance(input_path, str) and input_path in file_node_by_path:
                _add_edge(
                    edges, nodes, ev_nid, file_node_by_path[input_path],
                    "stale_dependency" if is_stale else "depends_on",
                )

    # Wire TeX manuscript dependencies and ev:<id> citations.
    for paper_nid, text in tex_texts:
        paper_node = nodes[paper_nid]
        for match in _TEX_DEP.finditer(text):
            raw_target = match.group(1).strip()
            for candidate in (raw_target, f"{raw_target}.tex", f"{raw_target}.bib"):
                dep_nid = file_node_by_path.get(candidate)
                if dep_nid is not None and dep_nid != paper_nid:
                    _add_edge(edges, nodes, paper_nid, dep_nid, "depends_on")
                    break
        seen_ev_tokens: set[str] = set()
        for match in _EV_REF.finditer(text):
            token = match.group(1)
            if token in seen_ev_tokens:
                continue
            seen_ev_tokens.add(token)
            resolved = _resolve_ev_token(token, pins)
            if resolved is None:
                paper_node.stale = True
                paper_node.open_obligations += 1
                continue
            ev_nid = f"evidence:{resolved['evidence_id']}"
            _add_edge(edges, nodes, paper_nid, ev_nid, "cites")
            if resolved["status"] in {"stale", "missing", "withdrawn"}:
                paper_node.stale = True
                paper_node.open_obligations += 1
                _add_edge(edges, nodes, paper_nid, ev_nid, "stale_dependency")

    # Wire owner-private research threads passively when thread store exists.
    threads_left: Limited | None = None
    if owner is not None and (owner / "notebook-threads.sqlite3").is_file():
        thread_list, threads_left = last(
            threads.handle(project, owner, "list", {})["threads"], LIMITS.notebook_threads_read_max, Part.THREADS
        )
        for item in thread_list:
            tid = item["id"]
            tnid = f"thread:{tid}"
            is_stale = item.get("base_revision") != snapshot.revision
            nodes[tnid] = _NodeRec(
                id=tnid,
                title=_trim(item["title"]),
                kind="thread",
                stale=is_stale,
                open_obligations=1 if item.get("paused") else 0,
                thread_id=tid,
            )
        for item in thread_list:
            tnid = f"thread:{item['id']}"
            is_stale = nodes[tnid].stale
            parent_tid = item.get("parent_id")
            if isinstance(parent_tid, str) and f"thread:{parent_tid}" in nodes:
                _add_edge(edges, nodes, tnid, f"thread:{parent_tid}", "depends_on")
            sel = item.get("fork_selection")
            if isinstance(sel, dict) and sel.get("kind") == "block":
                target_bid = sel.get("target_id")
                if isinstance(target_bid, str):
                    target_nid = (
                        f"block:{target_bid}"
                        if f"block:{target_bid}" in nodes
                        else f"page:{block_to_page[target_bid]}"
                        if target_bid in block_to_page
                        else None
                    )
                    if target_nid is not None:
                        _add_edge(
                            edges,
                            nodes,
                            tnid,
                            target_nid,
                            "stale_dependency" if is_stale else "depends_on",
                        )

    total_nodes = len(nodes)
    total_edges = len(edges)
    all_edges = list(edges.keys())

    full_degrees: dict[str, int] = {nid: 0 for nid in nodes}
    backed_ids: set[str] = set()
    for src, dst, kind in all_edges:
        full_degrees[src] += 1
        full_degrees[dst] += 1
        for claim, other in ((src, dst), (dst, src)):
            if backs(kind, asdict(nodes[other]), from_work=other == src):
                backed_ids.add(claim)

    # Apply focus hop-depth neighborhood & filters deterministically.
    hop_distances: dict[str, int] | None = None
    candidate_ids: set[str] = set(nodes.keys())
    if query.focus_node_id is not None:
        if query.focus_node_id not in nodes:
            raise GraphError("unknown_focus_node", f"unknown node id: {query.focus_node_id}")
        adjacency: dict[str, list[str]] = {}
        for src, dst, _ in all_edges:
            adjacency.setdefault(src, []).append(dst)
            adjacency.setdefault(dst, []).append(src)
        assert query.hop_depth is not None
        hop_distances = bfs_hops(query.focus_node_id, query.hop_depth, adjacency)
        candidate_ids = set(hop_distances.keys())

    if query.kinds is not None:
        candidate_ids = {nid for nid in candidate_ids if nodes[nid].kind in query.kinds}
    if query.only_stale:
        candidate_ids = {nid for nid in candidate_ids if nodes[nid].stale}
    if query.only_open:
        candidate_ids = {nid for nid in candidate_ids if nodes[nid].open_obligations > 0}
    if query.only_orphans:
        candidate_ids = {nid for nid in candidate_ids if full_degrees[nid] == 0}
    if query.only_unbacked:
        candidate_ids = {
            nid for nid in candidate_ids if nodes[nid].kind in _CLAIM_KINDS and nid not in backed_ids
        }

    # Compute candidate degrees for deterministic truncation ranking.
    cand_degrees: dict[str, int] = {nid: 0 for nid in candidate_ids}
    for src, dst, _ in all_edges:
        if src in candidate_ids and dst in candidate_ids:
            cand_degrees[src] += 1
            cand_degrees[dst] += 1

    truncated = False
    if len(candidate_ids) > query.max_nodes:
        truncated = True
        ranked = sorted(
            candidate_ids,
            key=lambda nid: (
                0 if nid == query.focus_node_id else 1,
                0 if nodes[nid].stale else 1,
                -nodes[nid].open_obligations,
                -cand_degrees[nid],
                nid,
            ),
        )
        candidate_ids = set(ranked[: query.max_nodes])

    kept_edges = [
        edge for edge in all_edges if edge[0] in candidate_ids and edge[1] in candidate_ids
    ]
    kept_edges.sort(key=lambda e: (e[0], e[1], e[2]))

    degrees: dict[str, int] = {nid: 0 for nid in candidate_ids}
    for src, dst, _ in kept_edges:
        degrees[src] += 1
        degrees[dst] += 1

    kept_edges, edges_left = first(kept_edges, _MAX_EDGES, Part.LINKS)
    kept_nodes = sorted(
        (nodes[nid] for nid in candidate_ids),
        key=lambda n: (_KIND_INDEX[n.kind], -degrees[n.id], n.id),
    )

    if hop_distances is not None and query.focus_node_id in candidate_ids:
        coords, clusters = layout_focused(
            kept_nodes, hop_distances, degrees,
            node_kinds=NODE_KINDS, kind_index=_KIND_INDEX, kind_labels=_KIND_LABELS,
        )
    else:
        coords, clusters = layout_clustered(
            kept_nodes, kept_edges, degrees, node_kinds=NODE_KINDS, kind_labels=_KIND_LABELS,
        )

    node_payloads: list[dict[str, Any]] = []
    counts_by_kind: dict[str, int] = {}
    orphan_count = 0
    unbacked_count = 0
    for node in kept_nodes:
        x, y = coords[node.id]
        counts_by_kind[node.kind] = counts_by_kind.get(node.kind, 0) + 1
        is_orphan = full_degrees[node.id] == 0
        is_unbacked = node.kind in _CLAIM_KINDS and node.id not in backed_ids
        if is_orphan:
            orphan_count += 1
        if is_unbacked:
            unbacked_count += 1
        node_payloads.append(
            _node_payload(node, degrees[node.id], x, y, orphan=is_orphan, unbacked=is_unbacked)
        )

    edge_payloads: list[dict[str, Any]] = []
    counts_by_edge_kind: dict[str, int] = {}
    for src, dst, kind in kept_edges:
        counts_by_edge_kind[kind] = counts_by_edge_kind.get(kind, 0) + 1
        edge_payloads.append({"id": f"{src}|{kind}|{dst}", "source": src, "target": dst, "kind": kind})

    return {
        "nodes": node_payloads,
        "edges": edge_payloads,
        "clusters": clusters,
        "stats": {
            "node_count": len(node_payloads), "edge_count": len(edge_payloads),
            "total_nodes": total_nodes, "total_edges": total_edges,
            "stale_nodes": sum(1 for n in kept_nodes if n.stale),
            "stale_edges": counts_by_edge_kind.get("stale_dependency", 0),
            "orphan_nodes": orphan_count, "unbacked_claims": unbacked_count,
            "open_obligations": sum(n.open_obligations for n in kept_nodes),
            "counts_by_kind": counts_by_kind, "counts_by_edge_kind": counts_by_edge_kind,
            "truncated": truncated, "files_complete": files_complete, "limited": limited_wire((edges_left, threads_left)),
            "focus_node_id": query.focus_node_id,
            "hop_depth": query.hop_depth, "revision": snapshot.revision,
        },
    }


def handle(project: NotebookProject, owner: Path, action: str, params: dict) -> dict:
    """Handle studio RPC actions for Research Object Graph and unlinked mentions."""
    if action in {"view", "index"}:
        return build_graph(project, owner=owner, params=params)
    if action == "unlinked":
        return discover_unlinked_mentions(project, params)
    if action == "link_mention":
        return link_unlinked_mention(project, params)
    if action == "summary":
        graph = build_graph(project, owner=owner, params=params)
        snap = project.read()
        return build_graph_summary(graph, project_id=snap.project_id, project_title=snap.title)
    raise GraphError("unsupported_action", f"unknown graph action: {action}")
