"""Local Research Object Graph committed/staged/commit-receipt store.

Manages atomic, readback-verified JSON state across `.synth-notebook/graph.json`
and the private `0700` owner directory (`graph-stage.json`, `graph-commits.json`),
with strict path, node, edge, self-loop, duplicate, and dependency-cycle guards.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import stat
from collections import deque
from collections.abc import Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import notebook_chautauqua as chautauqua
from . import notebook_graph as graph_mod
from . import notebook_graph_assertions as assertions
from . import notebook_graph_recovery as recovery
from . import notebook_person as person
from . import notebook_project as projects
from . import notebook_theory as theory
from . import notebook_theory_graph as theory_graph
from .limits import LIMITS
from .notebook_chautauqua_floor import FloorState
from .notebook_graph_links import read_links
from .notebook_graph_recovery import GraphCLIError, _json_bytes, _sha256_bytes, proposal_digest
from .notebook_lock import let_go
from .notebook_project import NotebookProject, ProjectError, _open_metadata, _read, _write, new_id

__all__ = (
    "GRAPH_EDGE_KINDS",
    "GRAPH_NODE_KINDS",
    "GraphCLIError",
    "chautauqua_overview",
    "commit_staged",
    "compute_diff",
    "effective_graph",
    "lean_place",
    "load_commits_for_project",
    "normalize_mutation_payload",
    "proposal_digest",
    "resolve_owner_dir",
    "stage_mutation",
)

GRAPH_NODE_KINDS: tuple[str, ...] = ("claim", "theory", "experiment", "paper", "evidence")
GRAPH_EDGE_KINDS: tuple[str, ...] = (
    "supports", "refutes", "formalizes", "depends_on", "cites", "verifies",
)
_ACYCLIC_EDGE_KINDS = frozenset({"depends_on"})
_MUTATION_OPS = frozenset({"node_add", "node_update", "node_remove", "edge_add", "edge_remove"})

_STATE_SCHEMA = "synth.notebook-graph-state.v1"
_STAGE_SCHEMA = "synth.notebook-graph-stage.v1"
_COMMITS_SCHEMA = "synth.notebook-graph-commits.v1"
_COMMITTED_FILE = "graph.json"
_STAGE_FILE = "graph-stage.json"
_COMMITS_FILE = "graph-commits.json"

_NODE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/#-]{0,127}\Z")
_DECL_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.']{0,255}\Z")
_LABEL_RE = re.compile(r"^[A-Za-z0-9_.:/-]{1,256}\Z")
_SLUG_RE = re.compile(r"[^a-z0-9]+")
_FLOOR_RANK: dict[str, int] = {state.value: idx for idx, state in enumerate(FloorState)}
_MAX_CHAUTAUQUA_ITEMS = LIMITS.notebook_graph_chautauqua_items_max
_MAX_STAGE_MUTATIONS = LIMITS.notebook_graph_staged_changes_max


def _require_text(value: Any, field: str, *, maximum: int = 512, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or "\x00" in value:
        raise GraphCLIError("invalid_input", f"{field} must be a string without NUL bytes")
    cleaned = value.strip()
    if not allow_empty and not cleaned:
        raise GraphCLIError("invalid_input", f"{field} must be non-empty")
    if len(cleaned) > maximum:
        raise GraphCLIError("invalid_input", f"{field} exceeds {maximum} characters")
    return cleaned


def _validate_node_id(raw: Any) -> str:
    value = _require_text(raw, "node_id", maximum=128)
    if ".." in value or value.startswith("/") or "\\" in value or not _NODE_ID_RE.fullmatch(value):
        raise GraphCLIError("invalid_node_id", f"unsafe or malformed node id: {value!r}")
    return value


def _validate_rel_path(raw: Any, field: str, *, suffix: str | None = None) -> str:
    value = _require_text(raw, field, maximum=512)
    if value.startswith("/") or "\\" in value:
        raise GraphCLIError("path_violation", f"{field} must be a relative POSIX path")
    parts = value.split("/")
    if any(part in {"", ".", ".."} or part.startswith(".") for part in parts):
        raise GraphCLIError("path_violation", f"{field} contains forbidden path segment: {value!r}")
    if suffix is not None and not value.endswith(suffix):
        raise GraphCLIError("path_violation", f"{field} must end with {suffix}")
    return value


def _validate_links(
    *, lean: str | None = None, experiment: str | None = None, paper: str | None = None
) -> dict[str, Any]:
    links: dict[str, Any] = {}
    if lean is not None:
        cleaned = _require_text(lean, "lean", maximum=512)
        if "::" not in cleaned:
            raise GraphCLIError("invalid_link", "lean link must have format <file.lean>::<name>")
        raw_file, _, raw_name = cleaned.partition("::")
        rel_file = _validate_rel_path(raw_file, "lean.file", suffix=".lean")
        decl_name = _require_text(raw_name, "lean.name", maximum=256)
        if not _DECL_NAME_RE.fullmatch(decl_name):
            raise GraphCLIError("invalid_link", f"invalid Lean declaration name: {decl_name!r}")
        links["lean"] = {"ref": f"{rel_file}::{decl_name}", "file": rel_file, "name": decl_name}
    if experiment is not None:
        cleaned = _require_text(experiment, "experiment", maximum=512)
        if cleaned.startswith("/") or "\\" in cleaned or ".." in cleaned.split("/"):
            raise GraphCLIError("path_violation", f"unsafe experiment link: {cleaned!r}")
        links["experiment"] = {"ref": cleaned}
    if paper is not None:
        cleaned = _require_text(paper, "paper", maximum=512)
        if cleaned.startswith("/") or "\\" in cleaned or ".." in cleaned.split("/"):
            raise GraphCLIError("path_violation", f"unsafe paper link: {cleaned!r}")
        entry: dict[str, Any] = {"ref": cleaned}
        if "#" in cleaned:
            raw_file, _, label = cleaned.partition("#")
            entry["file"] = _validate_rel_path(raw_file, "paper.file", suffix=".tex")
            entry["label"] = _require_text(label, "paper.label", maximum=256)
        elif ":" in cleaned and cleaned.partition(":")[0].endswith(".tex"):
            raw_file, _, line_str = cleaned.partition(":")
            entry["file"] = _validate_rel_path(raw_file, "paper.file", suffix=".tex")
            if not line_str.isdigit() or int(line_str) < 1:
                raise GraphCLIError("invalid_link", f"invalid paper line number: {line_str!r}")
            entry["line"] = int(line_str)
        elif cleaned.endswith(".tex"):
            entry["file"] = _validate_rel_path(cleaned, "paper.file", suffix=".tex")
        elif _LABEL_RE.fullmatch(cleaned):
            entry["label"] = cleaned
        else:
            raise GraphCLIError("invalid_link", f"invalid paper link: {cleaned!r}")
        links["paper"] = entry
    return links


def _links_of(raw: Mapping[str, Any]) -> dict[str, Any]:
    """The checked links of a mutation, given as references or in the form that the graph stores."""
    given = raw.get("links") if raw.get("links") is not None else {}
    if not isinstance(given, Mapping) or set(given) - {"lean", "experiment", "paper"}:
        raise GraphCLIError("invalid_link", "links hold lean, experiment and paper only")
    refs = {name: link.get("ref") if isinstance(link, Mapping) else link for name, link in given.items()}
    if None in refs.values():
        raise GraphCLIError("invalid_link", "a link needs its ref")
    refs |= {name: raw[name] for name in ("lean", "experiment", "paper") if raw.get(name) is not None}
    return _validate_links(**refs)


def _validate_tags(raw: Any) -> list[str]:
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)) or len(raw) > 32:
        raise GraphCLIError("invalid_input", "tags must be a list of at most 32 strings")
    return list(dict.fromkeys(_require_text(item, "tag", maximum=64) for item in raw))


def _auto_node_id(kind: str, title: str) -> str:
    slug = _SLUG_RE.sub("-", title.lower()).strip("-")[:24] or "item"
    return f"{kind}:{slug}-{_sha256_bytes(f'{kind}:{title}:{new_id()}'.encode())[:8]}"


def normalize_mutation_payload(op: str, raw: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and normalize a node/edge mutation payload for CLI and MCP callers."""
    if op not in _MUTATION_OPS:
        raise GraphCLIError("invalid_mutation", f"unsupported mutation op: {op!r}")
    if op == "node_add":
        kind = raw.get("kind")
        if kind not in GRAPH_NODE_KINDS:
            raise GraphCLIError("invalid_node_kind", f"unsupported node kind: {kind!r}")
        title = _require_text(raw.get("title"), "title", maximum=512)
        if raw.get("id"):
            nid = _validate_node_id(raw["id"])
        elif raw.get("idempotency_key") is not None:
            key = _require_text(raw["idempotency_key"], "idempotency_key", maximum=128)
            nid = f"{kind}:proposal-{_sha256_bytes(_json_bytes([kind, key, title]))[:32]}"
        else:
            nid = _auto_node_id(str(kind), title)
        links = _links_of(raw)
        return {
            "id": nid, "kind": str(kind), "title": title,
            "summary": _require_text(raw.get("summary", ""), "summary", maximum=4000, allow_empty=True),
            "links": links, "tags": _validate_tags(raw.get("tags")),
        }
    if op == "node_update":
        patch: dict[str, Any] = {"id": _validate_node_id(raw.get("id"))}
        if raw.get("title") is not None:
            patch["title"] = _require_text(raw["title"], "title", maximum=512)
        if raw.get("summary") is not None:
            patch["summary"] = _require_text(raw["summary"], "summary", maximum=4000, allow_empty=True)
        links = _links_of(raw)
        if links:
            patch["links"] = links
        if raw.get("tags") is not None:
            patch["tags"] = _validate_tags(raw["tags"])
        if set(patch) == {"id"}:
            raise GraphCLIError("empty_update", "node_update requires at least one field")
        return patch
    if op == "node_remove":
        return {"id": _validate_node_id(raw.get("id"))}
    extra = {}
    if op == "edge_add":
        for key in ("reason","source_passage","target_passage"):
            if raw.get(key) is not None:
                extra[key] = _require_text(raw[key],key,maximum=1024)
        if extra and "reason" not in extra:
            raise GraphCLIError("invalid_input", "an assertion needs a reason")
    elif raw.get("assertion_id") is not None:
        extra["assertion_id"] = _validate_node_id(raw["assertion_id"])
    return {
        **extra,
        "source": _validate_node_id(raw.get("source")),
        "target": _validate_node_id(raw.get("target")),
        "kind": raw.get("kind"),
    }


def resolve_owner_dir(
    project_root: Path, explicit_owner: Path | None = None, *, create: bool = True
) -> Path:
    """Resolve and validate the private `0700` owner directory disjoint from `project_root`."""
    try:
        resolved_root = project_root.resolve(strict=True)
    except OSError as exc:
        raise GraphCLIError("workspace_unavailable", f"cannot resolve workspace: {project_root}") from exc
    configured = os.environ.get("SYNTH_NOTEBOOK_STATE")
    raw = (
        explicit_owner
        if explicit_owner is not None
        else Path(configured)
        if configured and configured.strip()
        else Path.home() / "Library/Application Support/Synth Code/Notebook"
    )
    directory = raw.expanduser().absolute()
    if create and not directory.exists() and not directory.is_symlink():
        try:
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(directory, 0o700)
        except OSError as exc:
            raise GraphCLIError("owner_unavailable", f"cannot create owner directory: {directory}") from exc
    try:
        resolved = directory.resolve(strict=True)
    except OSError as exc:
        raise GraphCLIError("owner_unavailable", f"owner directory unavailable: {directory}") from exc
    if resolved != directory:
        raise GraphCLIError("unsafe_owner_dir", "owner directory must not contain symlinks")
    if resolved.is_relative_to(resolved_root) or resolved_root.is_relative_to(resolved):
        raise GraphCLIError("unsafe_owner_dir", "owner directory must be disjoint from workspace")
    info = resolved.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise GraphCLIError("unsafe_owner_dir", "owner directory must be private 0700 owned by current user")
    return resolved


@contextmanager
def _lock_owner(owner: Path, *, exclusive: bool):
    descriptor = os.open(owner, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield descriptor
    finally:
        let_go(descriptor)


@contextmanager
def _locked_metadata(project: NotebookProject):
    """The notebook's own folder, locked for one writer. The unlock reaches every copy of the descriptor."""
    with _open_metadata(project._directory) as descriptor:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        try:
            yield descriptor
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)


def _read_json_store(
    descriptor: int, directory: Path, filename: str, default: dict[str, Any], expected_schema: str
) -> dict[str, Any]:
    target = directory / filename
    if not target.exists() and not target.is_symlink():
        return json.loads(json.dumps(default))
    try:
        parsed = json.loads(_read(descriptor, filename).decode("utf-8"))
    except (ProjectError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise GraphCLIError("corrupt_store", f"invalid or unsafe store file {filename}") from exc
    recovery.normalize_schema(parsed, expected_schema)
    if not isinstance(parsed, dict) or parsed.get("schema") != expected_schema:
        raise GraphCLIError("corrupt_store", f"unexpected schema in {filename}")
    if expected_schema == _STAGE_SCHEMA:
        recovery.validate_stage(parsed)
    return parsed


def _write_verified_json(descriptor: int, filename: str, payload: dict[str, Any]) -> str:
    raw = _json_bytes(recovery.wire_store(payload))
    digest = _sha256_bytes(raw)
    try:
        _write(descriptor, filename, raw)
        persisted = _read(descriptor, filename)
    except ProjectError as exc:
        raise GraphCLIError("writeback_failed", f"failed writing {filename}: {exc}") from exc
    if persisted != raw or _sha256_bytes(persisted) != digest:
        raise GraphCLIError("writeback_failed", f"readback verification failed for {filename}")
    return digest


def _empty_state(project_id: str) -> dict[str, Any]:
    return {"schema": _STATE_SCHEMA, "project_id": project_id, "head_commit": None, "nodes": {}, "edges": []}


def load_committed_state(project: NotebookProject) -> dict[str, Any]:
    snapshot = project.read()
    with _open_metadata(project._directory) as descriptor:
        fcntl.flock(descriptor, fcntl.LOCK_SH)
        try:
            state = _read_json_store(
                descriptor, project._directory, _COMMITTED_FILE, _empty_state(snapshot.project_id), _STATE_SCHEMA
            )
        finally:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
    if state.get("project_id") != snapshot.project_id or not isinstance(state.get("nodes"), dict) or not isinstance(state.get("edges"), list):
        raise GraphCLIError("corrupt_store", "graph.json invalid or mismatched project_id")
    return state


def init_committed_state(project: NotebookProject) -> dict[str, Any]:
    snapshot = project.read()
    with _locked_metadata(project) as descriptor:
        # The workspace path may have been replaced while waiting for the lock.
        if projects._decode(_read(descriptor, projects._MANIFEST)).project_id != snapshot.project_id:
            raise GraphCLIError("commit_conflict", "notebook changed before graph initialization")
        if not projects._exists(descriptor, _COMMITTED_FILE):
            _write_verified_json(descriptor, _COMMITTED_FILE, _empty_state(snapshot.project_id))
    return load_committed_state(project)


def _load_graph_snapshot(project: NotebookProject, owner: Path) -> tuple[dict, dict]:
    with _lock_owner(owner, exclusive=False) as descriptor:
        store = _read_json_store(descriptor, owner, _STAGE_FILE, {"schema": _STAGE_SCHEMA, "projects": {}}, _STAGE_SCHEMA)
        committed = load_committed_state(project)
    project_id = committed["project_id"]
    entry = store["projects"].get(project_id)
    if entry and "pending_commit" in entry and recovery.verify(project_id, entry, committed):
        # A read must never replay mutations whose graph rename already succeeded.
        entry = None
    if entry is None:
        return committed, {"base_commit": None, "mutations": []}
    return committed, {"base_commit": entry.get("base_commit"), "mutations": list(entry["mutations"])}


def load_commits_for_project(owner: Path, project_id: str) -> list[dict[str, Any]]:
    with _lock_owner(owner, exclusive=False) as descriptor:
        store = _read_json_store(descriptor, owner, _COMMITS_FILE, {"schema": _COMMITS_SCHEMA, "projects": {}}, _COMMITS_SCHEMA)
    records = store.get("projects", {}).get(project_id)
    return list(records) if isinstance(records, list) else []


def _creates_cycle(edges: list[dict[str, Any]], source: str, target: str, kind: str) -> bool:
    if kind not in _ACYCLIC_EDGE_KINDS:
        return False
    adj: dict[str, list[str]] = {}
    for edge in edges:
        if edge["kind"] in _ACYCLIC_EDGE_KINDS:
            adj.setdefault(edge["source"], []).append(edge["target"])
    visited: set[str] = {target}
    queue: deque[str] = deque([target])
    while queue:
        cur = queue.popleft()
        if cur == source:
            return True
        for nxt in adj.get(cur, ()):
            if nxt not in visited:
                visited.add(nxt)
                queue.append(nxt)
    return False


def _apply_mutations(
    committed: Mapping[str, Any],
    mutations: list[dict[str, Any]],
    derived_ids: frozenset[str],
    derived_edges: list[dict[str, Any]],
) -> dict[str, Any]:
    nodes: dict[str, dict[str, Any]] = json.loads(json.dumps(committed["nodes"]))
    edges: list[dict[str, Any]] = json.loads(json.dumps(committed["edges"]))
    derived_edge_keys = {(e["source"], e["kind"], e["target"]) for e in derived_edges}
    for mut in mutations:
        op, payload = mut.get("op"), mut.get("payload")
        if op not in _MUTATION_OPS or not isinstance(payload, dict):
            raise GraphCLIError("invalid_mutation", f"unsupported staged mutation: {op!r}")
        if op == "node_add":
            nid = _validate_node_id(payload.get("id"))
            if nid in nodes or nid in derived_ids:
                raise GraphCLIError("duplicate_node", f"node already exists: {nid}")
            kind = payload.get("kind")
            if kind not in GRAPH_NODE_KINDS:
                raise GraphCLIError("invalid_node_kind", f"unsupported node kind: {kind!r}")
            nodes[nid] = {
                "id": nid, "kind": kind,
                "title": _require_text(payload.get("title"), "title", maximum=512),
                "summary": _require_text(payload.get("summary", ""), "summary", maximum=4000, allow_empty=True),
                "links": dict(payload.get("links") or {}), "tags": _validate_tags(payload.get("tags")),
            }
        elif op == "node_update":
            nid = _validate_node_id(payload.get("id"))
            if nid not in nodes:
                raise GraphCLIError("readonly_derived_node" if nid in derived_ids else "unknown_node", f"cannot update node: {nid}")
            cur = dict(nodes[nid])
            if "title" in payload:
                cur["title"] = _require_text(payload["title"], "title", maximum=512)
            if "summary" in payload:
                cur["summary"] = _require_text(payload["summary"], "summary", maximum=4000, allow_empty=True)
            if "links" in payload:
                before = cur.get("links")
                cur["links"] = {**(before if isinstance(before, dict) else {}), **payload["links"]}
            if "tags" in payload:
                cur["tags"] = _validate_tags(payload["tags"])
            nodes[nid] = cur
        elif op == "node_remove":
            nid = _validate_node_id(payload.get("id"))
            if nid not in nodes:
                raise GraphCLIError("readonly_derived_node" if nid in derived_ids else "unknown_node", f"cannot remove node: {nid}")
            del nodes[nid]
            edges = [e for e in edges if e["source"] != nid and e["target"] != nid]
        elif op == "edge_add":
            src, dst, kind = _validate_node_id(payload.get("source")), _validate_node_id(payload.get("target")), payload.get("kind")
            if kind not in GRAPH_EDGE_KINDS:
                raise GraphCLIError("invalid_edge_kind", f"unsupported edge kind: {kind!r}")
            if src == dst:
                raise GraphCLIError("self_loop", f"self-loop edge rejected: {src}")
            known = set(nodes) | set(derived_ids)
            if src not in known or dst not in known:
                raise GraphCLIError("unknown_node", f"unknown edge endpoint: {src if src not in known else dst}")
            if "assertion" not in mut and (src, kind, dst) in ({(e["source"], e["kind"], e["target"]) for e in edges} | derived_edge_keys):
                raise GraphCLIError("duplicate_edge", f"edge already exists: {src} -[{kind}]-> {dst}")
            if _creates_cycle([*derived_edges, *edges], src, dst, kind):
                raise GraphCLIError("cycle_detected", f"edge creates dependency cycle: {src} -> {dst}")
            edges.append({"id": f"{src}|{kind}|{dst}", "source": src, "target": dst, "kind": kind, **mut.get("assertion", {})})
        elif op == "edge_remove":
            src, dst, kind = _validate_node_id(payload.get("source")), _validate_node_id(payload.get("target")), payload.get("kind")
            if kind not in GRAPH_EDGE_KINDS:
                raise GraphCLIError("invalid_edge_kind", f"unsupported edge kind: {kind!r}")
            before_len = len(edges)
            try:
                edges = assertions.remove_one(edges,payload)
            except ValueError as exc:
                raise GraphCLIError("ambiguous_edge",str(exc)) from exc
            if len(edges) == before_len:
                raise GraphCLIError("unknown_edge", f"edge not found: {src} -[{kind}]-> {dst}")
    edges.sort(key=lambda e: (e["source"], e["kind"], e["target"]))
    return {
        "schema": _STATE_SCHEMA, "project_id": committed["project_id"], "head_commit": committed["head_commit"],
        "nodes": {nid: nodes[nid] for nid in sorted(nodes)}, "edges": edges,
    }


def _diff_states(before: Mapping[str, Any], after: Mapping[str, Any]) -> dict[str, Any]:
    bn, an = before["nodes"], after["nodes"]
    updated = [
        {
            "id": nid, "before": bn[nid], "after": an[nid],
            "changed_fields": sorted(k for k in set(bn[nid]) | set(an[nid]) if bn[nid].get(k) != an[nid].get(k)),
        }
        for nid in sorted(set(bn) & set(an))
        if bn[nid] != an[nid]
    ]
    be = {e["id"]: e for e in before["edges"]}
    ae = {e["id"]: e for e in after["edges"]}
    return {
        "nodes": {
            "added": [an[nid] for nid in sorted(set(an) - set(bn))],
            "updated": updated,
            "removed": [bn[nid] for nid in sorted(set(bn) - set(an))],
        },
        "edges": {
            "added": [ae[k] for k in sorted(set(ae) - set(be))],
            "removed": [be[k] for k in sorted(set(be) - set(ae))],
        },
    }


def chautauqua_overview(project: NotebookProject, owner: Path) -> dict[str, Any]:
    """Summarize Chautauqua Lite locks and weakest-dependency floors across Lean declarations."""
    snapshot = project.read()
    dep_graph = theory_graph.project_dependency_graph(project)
    receipts = theory._project_receipts(owner, snapshot.project_id)
    decls = [d for d in dep_graph.get("declarations", []) if d.get("kind") in {"theorem", "lemma"}][:_MAX_CHAUTAUQUA_ITEMS]
    items, floors, locked_count, drifted_count = [], {}, 0, 0
    for decl in decls:
        summary = chautauqua.chautauqua_summary(
            project, owner, snapshot, receipts, file=decl["file"], name=decl["name"], graph=dep_graph
        )
        lock, floor = summary["statement_lock"], summary["floor"]
        locked_count += int(bool(lock["locked"]))
        drifted_count += int(bool(lock["drifted"]))
        floors[floor["state"]] = floors.get(floor["state"], 0) + 1
        items.append({
            "file": decl["file"], "name": decl["name"], "lock_state": lock["state"],
            "adversarial_state": summary["adversarial"]["state"],
            "floor_state": floor["state"], "weakest_declaration": floor["weakest_declaration"],
        })
    weakest_floor = min(floors, key=lambda st: _FLOOR_RANK.get(st, 999)) if floors else "none"
    return {
        "service": "chautauqua-lite", "declarations_count": len(items),
        "locked_count": locked_count, "drifted_count": drifted_count,
        "floors": floors, "weakest_floor": weakest_floor, "items": items,
    }


def lean_place(node: Mapping[str, Any]) -> tuple[Any, Any]:
    """The Lean file and declaration that a node stands for. A stored link without them stands for none."""
    link = read_links(node).links.get("lean")
    return (link.get("file"), link.get("name")) if link is not None else (node.get("file_path"), node.get("declaration_name"))


def effective_graph(project: NotebookProject, owner: Path, *, include_staged: bool = True) -> dict[str, Any]:
    """Combine derived notebook graph, committed explicit state, and optional staged mutations.

    `nodes` hold readable links only, and name the others in `link_errors`. `committed` and `explicit` stay as stored.
    """
    committed, stage = _load_graph_snapshot(project, owner)
    derived = graph_mod.build_graph(project, owner=owner)
    derived_nodes = {n["id"]: {**n, "origin": "derived", "staged": False} for n in derived["nodes"]}
    derived_edges = [{**e, "origin": "derived", "staged": False} for e in derived["edges"]]
    explicit = _apply_mutations(committed, stage["mutations"] if include_staged else [], frozenset(derived_nodes), derived_edges)
    diff = _diff_states(committed, explicit)
    staged_nids = {n["id"] for n in (*diff["nodes"]["added"], *diff["nodes"]["updated"])}
    staged_ekeys = {e["id"] for e in diff["edges"]["added"]}
    reviewed_edges = assertions.decorate(project.read(),explicit)
    merged_nodes = {**derived_nodes, **{nid: {**read_links(rec).onto(rec), "origin": "explicit", "staged": nid in staged_nids} for nid, rec in explicit["nodes"].items()}}
    merged_edges = sorted(
        [*derived_edges, *({**e, "origin": "explicit", "staged": e["id"] in staged_ekeys} for e in reviewed_edges)],
        key=lambda e: (e["source"], e["kind"], e["target"]),
    )
    return {"committed": committed, "explicit": explicit, "stage": stage, "diff": diff, "derived": derived, "nodes": merged_nodes, "edges": merged_edges}


def _recover(owner_fd: int, owner: Path, stage: dict, state: dict) -> dict | None:
    """Both writer locks are held until receipt readback and stage cleanup finish."""
    project_id = state["project_id"]
    entry = stage["projects"].get(project_id)
    if not entry or "pending_commit" not in entry:
        return None
    receipt = recovery.verify(project_id, entry, state)
    if receipt is None:
        del entry["pending_commit"]
    else:
        history = _read_json_store(owner_fd, owner, _COMMITS_FILE,
            {"schema": _COMMITS_SCHEMA, "projects": {}}, _COMMITS_SCHEMA)
        if recovery.retain(history, receipt):
            _write_verified_json(owner_fd, _COMMITS_FILE, history)
        del stage["projects"][project_id]
    _write_verified_json(owner_fd, _STAGE_FILE, stage)
    return receipt


def _check_proposals(mutations: list[dict[str, Any]], revision: str, head: str | None) -> None:
    # Never infer the base of a legacy proposal from today's notebook.
    for item in mutations:
        if item.get("project_revision") != revision or "base_commit" not in item or item["base_commit"] != head:
            raise GraphCLIError("commit_conflict", "proposal base changed or unknown; review and resubmit")


def stage_mutation(
    project: NotebookProject, owner: Path, op: str, payload: dict[str, Any], *, actor: str = person.NOT_RECORDED,
    grant_id: str | None = None, expected_revision: str | None = None, expected_proposals: str | None = None,
    idempotency_key: str | None = None, expected_head: str | None = None,
) -> dict[str, Any]:
    """Validate and append one graph mutation to private `graph-stage.json` with readback check."""
    if op not in _MUTATION_OPS:
        raise GraphCLIError("invalid_mutation", f"unsupported mutation op: {op!r}")
    owner_dir = resolve_owner_dir(project.root, owner, create=True)
    committed = load_committed_state(project)
    derived = graph_mod.build_graph(project, owner=owner_dir)
    derived_ids, derived_edges = frozenset(n["id"] for n in derived["nodes"]), list(derived["edges"])
    project_id = committed["project_id"]
    revision = derived["stats"]["revision"]
    if idempotency_key is not None:
        idempotency_key = _require_text(idempotency_key, "idempotency_key", maximum=128)
    with _lock_owner(owner_dir, exclusive=True) as descriptor, _locked_metadata(project) as meta_fd:
        current = project.read()
        live = _read_json_store(meta_fd, project._directory, _COMMITTED_FILE, _empty_state(project_id), _STATE_SCHEMA)
        if current.project_id != project_id or current.revision != revision or live != committed:
            raise GraphCLIError("commit_conflict", "notebook or graph changed while staging")
        store = _read_json_store(descriptor, owner_dir, _STAGE_FILE, {"schema": _STAGE_SCHEMA, "projects": {}}, _STAGE_SCHEMA)
        _recover(descriptor, owner_dir, store, live)
        entry = store["projects"].get(project_id)
        if not isinstance(entry, dict) or not entry.get("mutations"):
            entry = {"base_commit": committed["head_commit"], "mutations": []}
        elif entry.get("base_commit") != committed["head_commit"]:
            raise GraphCLIError("commit_conflict", "committed graph changed; inspect the changes, or drop them with `synth-code graph drop`")
        prior = entry["mutations"]
        if idempotency_key is not None:
            history = _read_json_store(descriptor, owner_dir, _COMMITS_FILE,
                {"schema": _COMMITS_SCHEMA, "projects": {}}, _COMMITS_SCHEMA)
            replay_key = _sha256_bytes(_json_bytes([actor,grant_id,idempotency_key]))
            for receipt in reversed(history["projects"].get(project_id, [])):
                for change in receipt.get("proposal_details", ()):
                    if change.get("replay_key") != replay_key:
                        continue
                    if change["request_digest"] != _sha256_bytes(_json_bytes([op,payload])):
                        raise GraphCLIError("commit_conflict","proposal key already committed a different edit")
                    return {"schema":"synth.notebook-graph-stage-receipt.v1","staged":False,"replayed":True,
                            "project_id":project_id,"commit_sha256":receipt["commit_sha256"],
                            "mutation":{"mutation_id":change["mutation_id"]},"staged_count":len(prior)}
        if expected_head is not None and expected_head != (committed["head_commit"] or "initial"):
            raise GraphCLIError("commit_conflict", "graph head changed during review")
        if expected_revision is not None and expected_revision != revision:
            raise GraphCLIError("commit_conflict", "proposal names a different notebook revision")
        _check_proposals(prior, revision, committed["head_commit"])
        digest = proposal_digest(project_id, committed["head_commit"], prior)
        for item in prior:
            same_writer = item.get("grant_id") == grant_id and item["actor"] == actor
            if same_writer and idempotency_key is not None and item.get("idempotency_key") == idempotency_key:
                if item["op"] != op or item["payload"] != payload:
                    raise GraphCLIError("commit_conflict", "proposal key already names a different edit")
                return {
                    "schema": "synth.notebook-graph-stage-receipt.v1", "staged": True, "project_id": project_id,
                    "mutation": item, "staged_count": len(prior), "replayed": True, "proposal_digest": digest,
                }
            if grant_id and not same_writer and assertions.same_selection(item["payload"], payload):
                raise GraphCLIError("commit_conflict", "selection already has a pending proposal")
        if expected_proposals is not None and digest != expected_proposals:
            independent = op == "edge_add" and "reason" in payload and expected_head is not None
            if not independent:
                raise GraphCLIError("commit_conflict", "proposals changed during review")
        if len(prior) >= _MAX_STAGE_MUTATIONS:
            raise GraphCLIError("stage_limit", "too many staged mutations; commit first")
        mutation: dict[str, Any] = {
            "mutation_id": new_id()[:12], "op": op, "payload": payload,
            "actor": actor, "staged_at": datetime.now(UTC).isoformat(),
            "project_revision": revision, "base_commit": committed["head_commit"],
            **({"idempotency_key": idempotency_key} if idempotency_key is not None else {}),
            **({"grant_id": grant_id} if grant_id is not None else {}),
        }
        if op == "edge_add" and "reason" in payload:
            try:
                mutation["assertion"] = assertions.assertion(
                    current,committed["nodes"],payload,actor,mutation["mutation_id"])
            except ValueError as exc:
                raise GraphCLIError("invalid_selection",str(exc)) from exc
        candidate = [*entry["mutations"], mutation]
        diff = _diff_states(committed, _apply_mutations(committed, candidate, derived_ids, derived_edges))
        entry["mutations"] = candidate
        store["projects"][project_id] = entry
        stage_sha256 = _write_verified_json(descriptor, _STAGE_FILE, store)
    return {
        "schema": "synth.notebook-graph-stage-receipt.v1", "staged": True, "project_id": project_id,
        "mutation": mutation, "staged_count": len(candidate), "stage_sha256": stage_sha256,
        "proposal_digest": proposal_digest(project_id, committed["head_commit"], candidate),
        "diff_counts": {
            "nodes_added": len(diff["nodes"]["added"]), "nodes_updated": len(diff["nodes"]["updated"]),
            "nodes_removed": len(diff["nodes"]["removed"]), "edges_added": len(diff["edges"]["added"]),
            "edges_removed": len(diff["edges"]["removed"]),
        },
    }


def compute_diff(project: NotebookProject, owner: Path) -> dict[str, Any]:
    """Return structured JSON diff of staged node/edge mutations against committed local state."""
    owner_dir = resolve_owner_dir(project.root, owner, create=True)
    eff = effective_graph(project, owner_dir, include_staged=True)
    diff = eff["diff"]
    has_changes = any(diff["nodes"].values()) or any(diff["edges"].values())
    return {
        "schema": "synth.notebook-graph-diff.v1", "project_id": eff["committed"]["project_id"],
        "base_commit": eff["committed"]["head_commit"], "staged": True, "has_changes": has_changes,
        "staged_count": len(eff["stage"]["mutations"]), "nodes": diff["nodes"], "edges": diff["edges"],
        "mutations": eff["stage"]["mutations"],
        "conflicting_endpoints": assertions.conflicts(eff["edges"]),
        "proposal_digest": proposal_digest(eff["committed"]["project_id"], eff["committed"]["head_commit"], eff["stage"]["mutations"]),
        "project_revision": eff["derived"]["stats"]["revision"],
        "stale_proposals": [item["mutation_id"] for item in eff["stage"]["mutations"]
                            if item.get("project_revision") != eff["derived"]["stats"]["revision"]
                            or item.get("base_commit") != eff["committed"]["head_commit"]],
    }


def drop_staged(project: NotebookProject, owner: Path) -> dict[str, Any]:
    """Forget every proposed change of this project. The committed graph stays."""
    owner_dir = resolve_owner_dir(project.root, owner, create=True)
    project_id = project.read().project_id
    with _lock_owner(owner_dir, exclusive=True) as descriptor, _locked_metadata(project) as meta_fd:
        store = _read_json_store(descriptor, owner_dir, _STAGE_FILE, {"schema": _STAGE_SCHEMA, "projects": {}}, _STAGE_SCHEMA)
        state = _read_json_store(meta_fd, project._directory, _COMMITTED_FILE, _empty_state(project_id), _STATE_SCHEMA)
        if state["project_id"] != project_id:
            raise GraphCLIError("corrupt_store", "unexpected graph project")
        _recover(descriptor, owner_dir, store, state)
        entry = store["projects"].pop(project_id, None) or {"mutations": []}
        _write_verified_json(descriptor, _STAGE_FILE, store)
    return {"schema": "synth.notebook-graph-drop.v1", "project_id": project_id, "dropped_count": len(entry["mutations"])}


@contextmanager
def _review_grants(project: NotebookProject, owner: Path, mutations: list[dict[str, Any]]):
    """Serialize publication with revocation. Expiry alone permits owner review."""
    from . import notebook_access as access

    requested = {(item["grant_id"], item["actor"]) for item in mutations if "grant_id" in item}
    if not requested:
        yield
        return
    with access._transaction(project, owner) as connection:
        grants = access._owner(connection, project, project.read(), "grant/list", {})["grants"]
        reviewable = {
            (grant["grant_id"], "agent:" + grant["agent_id"])
            for grant in grants
            if not grant["revoked"] and {"propose", "write"}.intersection(grant["permissions"])
        }
        if not requested <= reviewable:
            raise GraphCLIError("commit_conflict", "a proposal no longer has a reviewable grant")
        yield


def commit_staged(
    project: NotebookProject, owner: Path, message: str, *, expected_proposals: str | None = None,
    review_legacy_revision: str | None = None,
) -> dict[str, Any]:
    """Atomically apply staged mutations, write SHA-256 commit receipt, and clear stage after readback."""
    clean_message = _require_text(message, "message", maximum=512)
    owner_dir = resolve_owner_dir(project.root, owner, create=True)
    snapshot = project.read()
    project_id = snapshot.project_id
    derived = graph_mod.build_graph(project, owner=owner_dir)
    derived_ids, derived_edges = frozenset(n["id"] for n in derived["nodes"]), list(derived["edges"])
    with _lock_owner(owner_dir, exclusive=True) as owner_fd, _locked_metadata(project) as meta_fd:
        stage_store = _read_json_store(owner_fd, owner_dir, _STAGE_FILE, {"schema": _STAGE_SCHEMA, "projects": {}}, _STAGE_SCHEMA)
        committed = _read_json_store(meta_fd, project._directory, _COMMITTED_FILE, _empty_state(project_id), _STATE_SCHEMA)
        if committed["project_id"] != project_id:
            raise GraphCLIError("corrupt_store", "unexpected graph project")
        recovered = _recover(owner_fd, owner_dir, stage_store, committed)
        if recovered is not None:
            if recovered["message"] != clean_message or expected_proposals not in (None, recovered["proposal_digest"]):
                raise GraphCLIError("commit_conflict", "recovered a different committed proposal")
            return recovered
        commits_store = _read_json_store(owner_fd, owner_dir, _COMMITS_FILE,
            {"schema": _COMMITS_SCHEMA, "projects": {}}, _COMMITS_SCHEMA)
        entry = stage_store["projects"].get(project_id)
        if entry is None and expected_proposals is not None:
            # An acknowledgement can be lost even after stage cleanup. Require the exact review.
            history = commits_store["projects"].get(project_id, [])
            if history and history[-1].get("proposal_digest") == expected_proposals:
                latest = history[-1]
                if latest["commit_sha256"] == committed["head_commit"] and latest["message"] == clean_message:
                    return latest
        if not isinstance(entry, dict) or not entry.get("mutations"):
            raise GraphCLIError("nothing_staged", "no staged graph mutations to commit")
        mutations = list(entry["mutations"])
        if project.read() != snapshot or derived["stats"]["revision"] != snapshot.revision:
            raise GraphCLIError("commit_conflict", "notebook changed while reviewing proposals")
        if review_legacy_revision is None:
            _check_proposals(mutations, snapshot.revision, committed["head_commit"])
        else:
            recovery.check_legacy_review(mutations, review_legacy_revision, snapshot.revision, expected_proposals)
        digest = proposal_digest(project_id, committed["head_commit"], mutations)
        if expected_proposals is not None and digest != expected_proposals:
            raise GraphCLIError("commit_conflict", "proposals changed since review")
        if entry.get("base_commit") != committed["head_commit"]:
            raise GraphCLIError("commit_conflict", "committed graph changed since staging")
        next_state = _apply_mutations(committed, mutations, derived_ids, derived_edges)
        conflicts = assertions.conflicts([*derived_edges, *next_state["edges"]])
        diff = _diff_states(committed, next_state)
        introduced = {(edge["source"], edge["target"]) for edge in diff["edges"]["added"]}
        if introduced.intersection(conflicts) and expected_proposals is None:
            raise GraphCLIError("commit_conflict", "opposing assertions require exact proposal review")
        pending = recovery.prepare(project_id, snapshot.revision, clean_message, committed,
                                   next_state, mutations, digest, diff)
        receipt = pending["receipt"]
        next_state["head_commit"] = receipt["commit_sha256"]
        previous = commits_store["projects"].get(project_id, [])
        recovery.retain(commits_store, receipt)
        entry["pending_commit"] = pending
        _write_verified_json(owner_fd, _STAGE_FILE, stage_store)
        with project._write_lock(), _review_grants(project, owner_dir, mutations):
            if project.read() != snapshot:
                raise GraphCLIError("commit_conflict", "notebook changed before graph publication")
            _write_verified_json(meta_fd, _COMMITTED_FILE, next_state)
        try:
            _write_verified_json(owner_fd, _COMMITS_FILE, commits_store)
        except (GraphCLIError, OSError):
            # A rename can succeed before fsync or readback fails. Roll back only when
            # history stayed unchanged. Otherwise the pending receipt guides recovery.
            actual = _read_json_store(owner_fd, owner_dir, _COMMITS_FILE,
                {"schema": _COMMITS_SCHEMA, "projects": {}}, _COMMITS_SCHEMA)
            if actual["projects"].get(project_id, []) == previous:
                _write_verified_json(meta_fd, _COMMITTED_FILE, committed)
            raise
        del stage_store["projects"][project_id]
        _write_verified_json(owner_fd, _STAGE_FILE, stage_store)
    return receipt
